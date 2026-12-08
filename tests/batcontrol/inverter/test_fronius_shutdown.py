"""Tests for the shutdown (settings restore) of the Fronius GEN24 inverter.

Regression for R-I17: a failed restore of the battery config or the
time-of-use schedule was only logged at debug level by the
ResilientInverterWrapper, and a failed battery config restore also skipped
the time-of-use restore and the logout.
"""
import json
import logging
from unittest.mock import Mock

import pytest
from packaging import version

from batcontrol.inverter.fronius import FroniusWR
from batcontrol.inverter.group import InverterGroup
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper


def _bare_inverter(address='192.168.1.100', inverter_num=0):
    """FroniusWR without running __init__ (no HTTP), restore steps mocked."""
    inverter = FroniusWR.__new__(FroniusWR)
    inverter.address = address
    inverter.inverter_num = inverter_num
    inverter.inverter_type = 'fronius_gen24'
    inverter.restore_battery_config = Mock()
    inverter.restore_time_of_use_config = Mock()
    inverter.logout = Mock()
    return inverter


class TestFroniusShutdown:
    def test_all_steps_run_on_success(self):
        inverter = _bare_inverter()

        inverter.shutdown()

        inverter.restore_battery_config.assert_called_once()
        inverter.restore_time_of_use_config.assert_called_once()
        inverter.logout.assert_called_once()

    def test_failed_battery_restore_does_not_skip_later_steps(self):
        inverter = _bare_inverter()
        inverter.restore_battery_config.side_effect = RuntimeError(
            'failed to restore battery config')

        with pytest.raises(RuntimeError) as excinfo:
            inverter.shutdown()

        inverter.restore_time_of_use_config.assert_called_once()
        inverter.logout.assert_called_once()
        message = str(excinfo.value)
        assert '192.168.1.100' in message
        assert 'battery config restore' in message
        assert 'failed to restore battery config' in message
        assert 'time of use' not in message

    def test_all_failures_are_reported_together(self):
        inverter = _bare_inverter()
        inverter.restore_battery_config.side_effect = RuntimeError('bat')
        inverter.restore_time_of_use_config.side_effect = KeyError('Power')
        inverter.logout.side_effect = ConnectionError('offline')

        with pytest.raises(RuntimeError) as excinfo:
            inverter.shutdown()

        message = str(excinfo.value)
        assert 'battery config restore: RuntimeError: bat' in message
        assert "time of use restore: KeyError: 'Power'" in message
        assert 'logout: ConnectionError: offline' in message


class TestFroniusShutdownLogging:
    """The wrapped inverter must never raise but log the failure as error."""

    @staticmethod
    def _errors(caplog):
        return [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_wrapped_failed_restore_is_logged_with_identity(self, caplog):
        inverter = _bare_inverter()
        inverter.restore_time_of_use_config.side_effect = RuntimeError(
            'Failed to set time of use configuration')

        with caplog.at_level(logging.DEBUG):
            ResilientInverterWrapper(inverter).shutdown()

        errors = self._errors(caplog)
        assert len(errors) == 1
        message = errors[0].getMessage()
        assert 'Inverter 0 (fronius_gen24)' in message
        assert '192.168.1.100' in message
        assert 'Failed to set time of use configuration' in message

    def test_group_of_wrapped_fronius_logs_each_failure(self, caplog):
        first = _bare_inverter('10.0.0.1', inverter_num=0)
        first.restore_battery_config.side_effect = RuntimeError('bat down')
        second = _bare_inverter('10.0.0.2', inverter_num=1)
        second.restore_battery_config.side_effect = RuntimeError('bat down')

        group = InverterGroup.__new__(InverterGroup)
        group._inverters = [ResilientInverterWrapper(first),
                            ResilientInverterWrapper(second)]
        with caplog.at_level(logging.DEBUG):
            group.shutdown()

        messages = [r.getMessage() for r in self._errors(caplog)]
        assert len(messages) == 2
        assert 'Inverter 0 (fronius_gen24)' in messages[0]
        assert '10.0.0.1' in messages[0]
        assert 'Inverter 1 (fronius_gen24)' in messages[1]
        assert '10.0.0.2' in messages[1]
        second.logout.assert_called_once()


class TestLogout:
    def test_no_response_does_not_raise(self):
        inverter = FroniusWR.__new__(FroniusWR)
        inverter.api_config = Mock(commands_logout_path='/logout')
        inverter.send_request = Mock(return_value=None)

        assert inverter.logout() is None


class TestRestoreTimeOfUseBackup:
    """restore_time_of_use_config must not hide a broken backup (PR #513)."""

    def _inverter(self, path):
        inverter = FroniusWR.__new__(FroniusWR)
        inverter.timeofuse_config_filename = str(path)
        inverter.set_time_of_use = Mock()
        return inverter

    def test_missing_backup_is_nothing_to_restore(self, tmp_path):
        inverter = self._inverter(tmp_path / 'missing.json')
        inverter.restore_time_of_use_config()
        inverter.set_time_of_use.assert_not_called()

    def test_unreadable_backup_raises_with_path(self, tmp_path):
        backup = tmp_path / 'tou.json'
        backup.mkdir()  # a directory cannot be read as a file
        inverter = self._inverter(backup)
        with pytest.raises(RuntimeError, match='not readable'):
            inverter.restore_time_of_use_config()
        inverter.set_time_of_use.assert_not_called()

    def test_invalid_json_raises_with_path(self, tmp_path):
        backup = tmp_path / 'tou.json'
        backup.write_text('{broken', encoding='utf-8')
        inverter = self._inverter(backup)
        with pytest.raises(RuntimeError, match='tou.json is not valid JSON'):
            inverter.restore_time_of_use_config()

    def test_broken_backup_is_reported_by_shutdown(self, tmp_path):
        backup = tmp_path / 'tou.json'
        backup.write_text('{broken', encoding='utf-8')
        inverter = _bare_inverter()
        inverter.timeofuse_config_filename = str(backup)
        del inverter.restore_time_of_use_config  # use the real method
        with pytest.raises(RuntimeError, match='time of use restore: .*not valid JSON'):
            inverter.shutdown()
        inverter.logout.assert_called_once()


class TestFailureWhileEnablingGridCharging:
    """The last step of the constructor: the inverter may have applied the
    setting although the caller only sees an error."""

    BATTERY_CONFIG = {
        'BAT_M0_SOC_MAX': 95, 'BAT_M0_SOC_MIN': 5, 'BAT_M0_SOC_MODE': 'auto',
        'HYB_BM_CHARGEFROMAC': False, 'HYB_EM_MODE': 0, 'HYB_EM_POWER': 0,
        'HYB_EVU_CHARGEFROMGRID': False, 'HYB_BACKUP_RESERVED': 10,
    }

    def _start(self, mocker, tmp_path, error, restore_error=None):
        """Run the real constructor against a simulated device, whose reply
        to enabling grid charging is lost. Returns the device settings."""
        device = dict(self.BATTERY_CONFIG)

        def send_request(_self, path, method='GET', payload='', **_kwargs):
            if method == 'GET':
                reply = {'timeofuse': []} if 'timeofuse' in path else device
                return Mock(text=json.dumps(reply), status_code=200)
            settings = json.loads(payload)
            if 'timeofuse' not in path:
                if len(settings) > 1 and restore_error:
                    raise restore_error
                device.update(settings)
                if settings == {'HYB_EVU_CHARGEFROMGRID': True}:
                    raise error
            return Mock(text=json.dumps({'writeSuccess': list(settings)}),
                        status_code=200)

        mocker.patch.object(FroniusWR, 'get_firmware_version',
                            return_value=version.parse('1.38.6-1'))
        mocker.patch.object(FroniusWR, '_verify_fronius_ids')
        mocker.patch.object(FroniusWR, 'get_powerunit_config', return_value={
            'backuppower': {'DEVICE_MODE_BACKUPMODE_TYPE_U16': 0}})
        mocker.patch.object(FroniusWR, 'send_request', autospec=True,
                            side_effect=send_request)
        with pytest.raises(type(error)) as excinfo:
            FroniusWR({
                'address': '192.0.2.1', 'user': 'customer',
                'password': 'secret', 'max_grid_charge_rate': 5000,
                'max_pv_charge_rate': 0, 'backup_directory': str(tmp_path)})
        assert excinfo.value is error
        return device

    @pytest.mark.parametrize('error, logged_errors', [
        (RuntimeError('reply lost'), ['RuntimeError: reply lost']),
        (KeyboardInterrupt(), []),  # a normal stop is no error
    ])
    def test_settings_are_restored(
            self, mocker, tmp_path, caplog, error, logged_errors):
        device = self._start(mocker, tmp_path, error)

        errors = [rec.getMessage() for rec in caplog.records
                  if rec.levelno >= logging.ERROR]
        assert len(errors) == len(logged_errors)
        assert all(text in message
                   for text, message in zip(logged_errors, errors))

        assert device['HYB_EVU_CHARGEFROMGRID'] is False
        # Backups are removed after a successful restore
        assert not list(tmp_path.iterdir())

    def test_failed_restore_is_logged_and_keeps_the_error(
            self, mocker, tmp_path, caplog):
        self._start(mocker, tmp_path, RuntimeError('reply lost'),
                    restore_error=RuntimeError('still offline'))

        assert 'may not have been restored' in caplog.text
        assert 'still offline' in caplog.text
        assert '192.0.2.1' in caplog.text
