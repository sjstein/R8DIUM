import importlib
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
os.environ.setdefault('R8DIUM_CONFIG_FILE', str(REPOSITORY_ROOT / 'r8dium_example.cfg'))
os.environ.setdefault('RUN8_EVENT_LOG', '')

botHandler = importlib.import_module('botHandler')
msgHandler = importlib.import_module('msgHandler')


def interaction_with_options(options, resolved=None):
    interaction = mock.MagicMock()
    interaction.user.name = 'admin'
    interaction.user.display_name = 'Admin'
    interaction.command.name = 'write_note'
    interaction.channel = 'yardmaster-chat'
    interaction.data = {'options': options}
    if resolved is not None:
        interaction.data['resolved'] = resolved
    return interaction


class LogMessageTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(botHandler.msgHandler, 'write_log_file')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_user_option_is_logged_by_name(self):
        interaction = interaction_with_options(
            [{'name': 'member', 'type': 6, 'value': '139302265046564864'},
             {'name': 'note', 'type': 3, 'value': 'spawned AI traffic'}],
            {'users': {'139302265046564864': {'username': 'engineer', 'global_name': 'Engineer Bob'}},
             'members': {'139302265046564864': {'nick': None}}})
        message = botHandler.log_message(interaction)
        self.assertIn('write_note @Engineer Bob spawned AI traffic', message)
        self.assertNotIn('139302265046564864', message)

    def test_member_nickname_is_preferred(self):
        interaction = interaction_with_options(
            [{'name': 'member', 'type': 6, 'value': '42'}],
            {'users': {'42': {'username': 'engineer'}}, 'members': {'42': {'nick': 'Bob (SoCal)'}}})
        self.assertIn('write_note @Bob (SoCal)`', botHandler.log_message(interaction))

    def test_unresolved_user_falls_back_to_id(self):
        interaction = interaction_with_options([{'name': 'member', 'type': 6, 'value': '42'}])
        self.assertIn('write_note 42`', botHandler.log_message(interaction))


class SuspendUserTests(unittest.TestCase):
    def test_unknown_user_returns_negative(self):
        with mock.patch.object(msgHandler.dbAccess, 'get_element', return_value=-1):
            self.assertEqual(msgHandler.suspend_user('1', 'today', 'left', []), -1)

    def test_blank_sid_returns_negative_instead_of_raising(self):
        with mock.patch.object(msgHandler.dbAccess, 'get_element', return_value=''):
            self.assertEqual(msgHandler.suspend_user('1', 'today', 'left', []), -1)

    def test_known_user_returns_sid(self):
        with mock.patch.object(msgHandler.dbAccess, 'get_element', return_value='7'), \
                mock.patch.object(msgHandler.dbAccess, 'set_element'), \
                mock.patch.object(msgHandler.dbAccess, 'save_db'), \
                mock.patch.object(msgHandler.dbAccess, 'write_security_file'), \
                mock.patch.object(msgHandler, 'add_note'):
            self.assertEqual(msgHandler.suspend_user('1', 'today', 'left', []), 7)


if __name__ == '__main__':
    unittest.main()
