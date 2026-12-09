#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The Generic Exporter Operator Charm."""

import logging
import socket
from pathlib import Path
from typing import List, Optional, Union

import ops
import yaml
from charms.grafana_agent.v0.cos_agent import COSAgentProvider
from pydantic import ValidationError

from config import CharmConfig
from snap_manager import SnapClient, SnapRejectedError
from snap_singleton import SingletonSnapManager
from utils import (
    Confinement,
    SnapInfo,
    SnapNotFoundError,
    check_metrics_endpoint,
    decode_secret_with_retry,
    flatten_dict,
    get_snap_info,
    merge_dicts,
)

logger = logging.getLogger(__name__)


CONFIG_PARENT_DIR = "/run"
ALERTS_RESOURCE_NAME = "alerts"
ALERTS_TARGET_FILE = "alerts.yaml"
COS_AGENT_RELATION_NAME = "cos-agent"


class CharmError(Exception):
    """Base class for all charm errors."""


class CharmConfigError(CharmError):
    """Raised when charm config is invalid."""


class CharmInstallError(CharmError):
    """Raised when charm installation fails."""


class CharmStatusError(CharmError):
    """Raised when charm status check fails."""


class CharmUninstallError(CharmError):
    """Raised when charm uninstallation fails."""


class CharmRetryError(Exception):
    """Raised when an operation failed in a way that is worth retrying.

    Deliberately not a CharmError: it propagates out of the event handler so the hook fails and
    Juju retries it, rather than the unit going to a status that nothing would ever revisit.
    """


class GenericExporterOperatorCharm(ops.CharmBase):
    """Charm the service."""

    stored = ops.StoredState()

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)

        self.conf = CharmConfig()
        self.stored.set_default(snap_channel_unresolved=False)

        self.framework.observe(self.on.install, self.reconcile)
        self.framework.observe(self.on.config_changed, self.reconcile)
        self.framework.observe(self.on.update_status, self.reconcile)
        self.framework.observe(self.on.remove, self.remove)
        self.framework.observe(self.on.secret_changed, self.reconcile)
        self.framework.observe(self.on[COS_AGENT_RELATION_NAME].relation_changed, self.reconcile)

        self.framework.observe(self.on.dump_alerts_action, self.dump_alerts)

        self.cos = self._configure_cos_relation()

    # PROPERTIES

    @property
    def rules_dir(self) -> Path:
        """Path to the directory where alerting rules are stored."""
        unit_id = self.unit.name.split("/")[1]
        return Path(f"{CONFIG_PARENT_DIR}/{self.app.name}-{unit_id}/")

    @property
    def snap_client(self) -> Optional[SnapClient]:
        """Return the snap client."""
        if self.conf.snap_name:
            return SnapClient(self.conf.snap_name)
        return None

    @property
    def cos_agent_related(self) -> bool:
        """Return whether the cos-agent relation is present."""
        return bool(self.model.relations.get(COS_AGENT_RELATION_NAME))

    @property
    def singleton_manager(self) -> SingletonSnapManager:
        """Return the singleton snap manager for this unit."""
        return SingletonSnapManager(self.unit.name)

    @property
    def get_installed_snap_names(self) -> List[str]:
        """Return a list of installed snap names registered for this unit."""
        snaps = self.singleton_manager.get_snaps()
        return [snap_name for snap_name, _ in snaps]

    # EVENT HANDLERS

    def reconcile(self, event: ops.EventBase) -> None:
        """Reconcile the charm state."""
        try:
            self._validate_config()
            self._check_colocated_units()

            will_install = self.conf.snap_name not in self.get_installed_snap_names
            snap_info = self._resolve_snap(event, will_install)
            if snap_info is not None:
                self.conf.snap_revision = snap_info.revision

            if will_install:
                self._log_and_set_status(ops.MaintenanceStatus("Installing charm resources"))
                self._remove()
                self._install()

            if isinstance(event, ops.ConfigChangedEvent):
                self._log_and_set_status(ops.MaintenanceStatus("Updating configuration"))
                self._configure()

            self._check_status()
            self._log_and_set_status(ops.ActiveStatus())
        except CharmError as ce:
            self._log_and_set_status(ops.BlockedStatus(str(ce)))

    def remove(self, event: ops.RemoveEvent) -> None:
        """Handle the remove event."""
        self._log_and_set_status(ops.MaintenanceStatus("Removing charm resources"))
        if Path.exists(self.rules_dir):
            for file in self.rules_dir.iterdir():
                file.unlink()
            self.rules_dir.rmdir()

        self._remove()

    # ACTION HANDLERS

    def dump_alerts(self, event: ops.ActionEvent) -> None:
        """Handle the dump-alerts action."""
        path = self.rules_dir / ALERTS_TARGET_FILE
        if path.exists():
            content = path.read_text().strip()
            event.log(f"Configured Alerts:\n{content}")
            event.set_results({"status": "success", "path": str(path)})
        else:
            event.set_results({"status": "no alerts configured"})

    # HELPER METHODS

    def _install(self) -> None:
        """Handle the install event.

        Raises:
            CharmInstallError: If the installation fails
        """
        if self.snap_client is None or self.conf.snap_revision is None:
            logger.info("No snap to install; skipping installation.")
            return

        self.singleton_manager.register(self.snap_client.name, self.conf.snap_revision)

        try:
            installed = self.snap_client.install(self.conf.snap_revision, self.conf.snap_classic)
        except SnapRejectedError as err:
            self.singleton_manager.unregister(self.snap_client.name, self.conf.snap_revision)
            raise CharmConfigError(str(err)) from err

        if not installed:
            # Otherwise the snap stays registered and the next event would skip the install.
            self.singleton_manager.unregister(self.snap_client.name, self.conf.snap_revision)
            raise CharmRetryError(
                f"Failed to install snap: {self.conf.snap_name}. See juju debug-log for details."
            )

        if not self.snap_client.enable_and_start():
            raise CharmInstallError(
                f"Failed to start snap services for: {self.conf.snap_name}. "
                "See juju debug-log for details."
            )

    def _check_colocated_units(self) -> None:
        """Raise CharmConfigError if another unit of this app is co-located on this machine.

        Raises:
            CharmConfigError: If a co-located unit of the same app is detected.
        """
        if self.conf.snap_name and self.singleton_manager.is_colocated_with_same_app(
            self.conf.snap_name, self.app.name
        ):
            raise CharmConfigError(
                "Another unit of this application is co-located on this machine. "
                "A single exporter-port config cannot serve multiple "
                "principals on the same machine."
            )

    def _check_status(self) -> None:
        """Check the status of the snap exporter.

        Raises:
            CharmStatusError: If the snap services are not active
        """
        if missing := self.conf.check_required_fields():
            raise CharmStatusError(f"Missing required configuration fields: {', '.join(missing)}")

        if self.snap_client is not None and not self.snap_client.check():
            raise CharmStatusError(f"Snap services for {self.conf.snap_name} are not active.")

        url = f"http://localhost:{self.conf.exporter_port}/{self.conf.metrics_path}"
        if not check_metrics_endpoint(url):
            raise CharmStatusError(f"Metrics endpoint for {self.conf.snap_name} is not reachable.")

        if not self.cos_agent_related:
            raise CharmStatusError(f"Missing relation: [{COS_AGENT_RELATION_NAME}]")

    def _configure(self) -> None:
        """Configure the snap exporter.

        Raises:
            CharmConfigError: If the configuration fails
        """
        self._set_workload_version()
        self._configure_alerts()

        if self.snap_client is None or self.conf.snap_revision is None:
            logger.info("No snap to configure; skipping configuration.")
            return

        self.snap_client.disable_and_stop()
        try:
            ensured = self.snap_client.ensure(self.conf.snap_revision, self.conf.snap_classic)
        except SnapRejectedError as err:
            self.snap_client.enable_and_start()  # Do not leave the exporter down
            raise CharmConfigError(str(err)) from err

        if not ensured:
            self.snap_client.enable_and_start()  # Do not leave the exporter down
            raise CharmRetryError(
                f"Failed to configure snap: {self.conf.snap_name}. See juju debug-log for details."
            )
        self.singleton_manager.update_registration(self.snap_client.name, self.conf.snap_revision)

        keys_to_unset = self._get_snap_config_diff()
        if keys_to_unset:
            if not self.snap_client.unset(keys_to_unset):
                raise CharmConfigError(
                    f"Failed to unset config keys {keys_to_unset} for snap: "
                    f"{self.conf.snap_name}. See juju debug-log for details."
                )
        if self.conf.snap_config and not self.snap_client.set(self.conf.snap_config):
            raise CharmConfigError(
                f"Failed to set config for snap: {self.conf.snap_name}. "
                "See juju debug-log for details."
            )

        if self.conf.snap_plugs:
            if not self.snap_client.connect(self.conf.snap_plugs):
                raise CharmConfigError(
                    (
                        f"Failed to connect plugs {self.conf.snap_plugs} for snap: "
                        f"{self.conf.snap_name}. See juju debug-log for details."
                    )
                )

        if not self.snap_client.enable_and_start():
            raise CharmConfigError(
                (
                    f"Failed to restart snap services for: {self.conf.snap_name}. "
                    "See juju debug-log for details."
                )
            )

    def _remove(self) -> None:
        """Remove the snap exporter.

        Raises:
            CharmUninstallError: If the removal fails
        """
        snaps = self.singleton_manager.get_snaps()
        if not snaps:
            logger.info("No snaps registered for this unit; skipping removal.")
            return

        for snap_name, snap_revision in snaps:
            snap_client = SnapClient(snap_name)

            self.singleton_manager.unregister(snap_name, snap_revision)
            if not self.singleton_manager.is_used_by_other_units(snap_name):
                if not snap_client.remove():
                    logger.error("Failed to uninstall snap: %s", snap_name)
                    raise CharmUninstallError(
                        f"Failed to uninstall snap: {snap_name}. See juju debug-log for details."
                    )

    def _configure_alerts(self) -> None:
        """Configure the alerts for the exporter."""
        try:
            resource_path = self.model.resources.fetch(ALERTS_RESOURCE_NAME)
        except (ops.ModelError, NameError):  # pragma: no cover
            logger.info("No alerts resource provided; skipping alerts configuration.")
            return

        try:
            content = resource_path.read_text().strip()
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(
                "Failed to read resource '%s': %s; skipping alerts configuration.",
                ALERTS_RESOURCE_NAME,
                e,
            )
            return

        if not content:
            logger.info("Alerts resource is empty; skipping configuration.")
            return

        if not self._validate_alerts_yaml(content):
            logger.warning(
                "Alerts resource '%s' is not valid YAML; skipping alerts configuration.",
                ALERTS_RESOURCE_NAME,
            )
            return

        self.rules_dir.mkdir(parents=True, exist_ok=True)
        destination = self.rules_dir / ALERTS_TARGET_FILE
        destination.write_text(content)

    def _configure_cos_relation(self) -> Optional[COSAgentProvider]:
        """Configure the COS relation databag."""
        try:
            config = self.load_config(CharmConfig)
        except ValidationError:
            return None

        if not config.exporter_port:
            return None

        job_name = f"{self.app.name}_{self.unit.name.split('/')[1]}_{config.snap_name}_metrics"

        return COSAgentProvider(
            self,
            scrape_configs=[
                {
                    "job_name": job_name,
                    "metrics_path": f"/{config.metrics_path}",
                    "static_configs": [
                        {
                            "targets": [f"localhost:{config.exporter_port}"],
                            "labels": {"instance": socket.getfqdn()},
                        }
                    ],
                }
            ],
            metrics_rules_dir=str(self.rules_dir),
            refresh_events=[self.on.config_changed],
        )

    def _set_workload_version(self) -> None:
        """Set the workload version based on the snap version."""
        client = self.snap_client
        if client is not None:
            self.unit.set_workload_version(client.snap_version or "unknown")
        else:
            self.unit.set_workload_version("")  # Nothing

    def _get_snap_config_diff(self) -> List[str]:
        """Returns the diff list of keys between new and old snap config.

        Returns:
            List of keys that are not present in the new config
        """
        snap_client = self.snap_client
        old_config = {} if not snap_client else snap_client.get_config()
        new_config = self.conf.snap_config or {}

        old_keys = set(flatten_dict(old_config).keys())
        new_keys = set(flatten_dict(new_config).keys())
        return list(old_keys - new_keys)

    def _log_and_set_status(
        self,
        status: Union[ops.ActiveStatus, ops.MaintenanceStatus, ops.BlockedStatus],
    ) -> None:
        """Set the status of the charm and logs the status message.

        Args:
            status: The status to set
        """
        if isinstance(status, ops.ActiveStatus):
            logger.info(status.message)
        elif isinstance(status, ops.MaintenanceStatus):
            logger.info(status.message)
        elif isinstance(status, ops.BlockedStatus):
            logger.warning(status.message)
        else:  # pragma: no cover
            raise ValueError(f"Unknown status type: {status}")

        self.unit.status = status

    def _validate_alerts_yaml(self, content: str) -> bool:
        """Validate the alerts YAML content.

        Args:
            content: The YAML content to validate

        Returns:
            True if the content is valid YAML, False otherwise
        """
        try:
            result = yaml.safe_load(content)
            return isinstance(result, (dict, list))
        except yaml.YAMLError as e:
            logger.warning(
                "YAML parsing error for alerts resource '%s': %s",
                ALERTS_RESOURCE_NAME,
                e,
            )
        return False

    def _validate_config(self) -> None:
        """Check the charm configs and raise error if they are not correct.

        Raises:
            CharmConfigError: If any of the charm configs is not correct
        """
        try:
            config = self.load_config(CharmConfig)
        except ValidationError as ve:
            logger.info(ve)
            messages = [err["msg"].removeprefix("Value error, ") for err in ve.errors()]
            raise CharmConfigError(f"Invalid configuration: {', '.join(messages)}")

        if config.snap_config_secret:
            try:
                secret_config = decode_secret_with_retry(self.model, config.snap_config_secret)
                config.snap_config = merge_dicts(secret_config, config.snap_config or {})
            except Exception as e:
                raise CharmConfigError(str(e))

        self.conf = config

    def _resolve_snap(self, event: ops.EventBase, will_install: bool) -> Optional[SnapInfo]:
        """Work out the revision and confinement of the snap, using the store only if required.

        The store is needed to turn a channel into a revision: when the snap is installed, on
        every config-changed, and again on later events only while a configured channel is known
        to be unresolvable, so that a channel that could not be resolved keeps the unit blocked
        on every event (e.g. update-status) instead of being forgotten. Otherwise the revision
        and the confinement that snapd already knows locally are used, so a store outage cannot
        affect a unit that has nothing to download, whatever its status. A pinned revision never
        needs the store: snapd validates it when the snap is installed.

        Args:
            event: The event being handled.
            will_install: Whether the snap is going to be installed by this hook.

        Returns:
            The snap revision and confinement, or None if no snap is configured. The confinement
            is assumed to be strict if it is unknown, i.e. a pinned revision not installed yet.

        Raises:
            CharmConfigError: If the snap does not exist, has no revision on the channel, or
                needs classic confinement that is not enabled.
            SnapStoreUnavailableError: If the store is needed but cannot be queried. This is not
                a CharmError, so the hook fails and Juju retries it.
        """
        snap_client = self.snap_client
        if snap_client is None or self.conf.snap_name is None:
            return None

        local_info = snap_client.installed_info()
        channel = self.conf.snap_channel
        channel_unresolved = self.stored.snap_channel_unresolved
        needs_store = (
            will_install
            or local_info is None
            or isinstance(event, ops.ConfigChangedEvent)
            or (channel is not None and channel_unresolved)
        )

        if channel is not None and needs_store:
            try:
                store_info = self._lookup_snap_info(self.conf.snap_name, channel)
                if store_info.revision is None:
                    raise CharmConfigError(
                        f"Could not determine revision for snap {self.conf.snap_name} "
                        f"on channel {channel}."
                    )
            except CharmConfigError:
                # Keep retrying the channel on later events instead of falling back to the
                # installed revision and reporting a status that hides the misconfiguration.
                self.stored.snap_channel_unresolved = True
                raise
            self.stored.snap_channel_unresolved = False
            snap_info = store_info
        else:
            logger.debug("Skipping snap store lookup for %s; not needed.", self.conf.snap_name)
            snap_info = SnapInfo(
                name=self.conf.snap_name,
                revision=(
                    local_info.revision
                    if channel is not None and local_info
                    else self.conf.snap_revision
                ),
                confinement=local_info.confinement if local_info else Confinement.STRICT,
            )

        if snap_info.confinement == Confinement.CLASSIC and not self.conf.snap_classic:
            raise CharmConfigError(
                f"Snap {self.conf.snap_name} requires classic confinement. "
                "Please enable 'snap-classic'."
            )
        return snap_info

    def _lookup_snap_info(self, snap_name: str, channel: str) -> SnapInfo:
        """Query the snap store for the revision of a snap on a channel.

        Raises:
            CharmConfigError: If the snap does not exist in the store.
        """
        try:
            return get_snap_info(snap_name, channel)
        except SnapNotFoundError as err:
            raise CharmConfigError(f"Could not find snap {snap_name} in the snap store.") from err


if __name__ == "__main__":  # pragma: nocover
    ops.main(GenericExporterOperatorCharm)
