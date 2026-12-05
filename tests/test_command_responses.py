import asyncio
import importlib
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

import discord

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
os.environ.setdefault('R8DIUM_CONFIG_FILE', str(REPOSITORY_ROOT / 'r8dium_example.cfg'))
os.environ.setdefault('RUN8_EVENT_LOG', '')

botHandler = importlib.import_module('botHandler')


def fake_interaction(interaction_id=1, command_name='show_user', deferred=False):
    interaction = mock.MagicMock()
    interaction.id = interaction_id
    interaction.type = discord.InteractionType.application_command
    interaction.command.name = command_name
    state = {'done': deferred}
    interaction.response.is_done.side_effect = lambda: state['done']

    async def defer(**kwargs):
        state['done'] = True

    interaction.response.defer = mock.AsyncMock(side_effect=defer)
    interaction.response.send_message = mock.AsyncMock()
    interaction.followup.send = mock.AsyncMock()
    return interaction


class CommandResponseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        botHandler._answered_interactions.clear()
        self.log = mock.patch.object(botHandler.msgHandler, 'write_log_file').start()
        self.addCleanup(mock.patch.stopall)

    def tree(self):
        client = mock.MagicMock()
        client._connection._command_tree = None
        return botHandler.DeferringCommandTree(client)

    async def test_every_command_is_deferred_before_it_runs(self):
        interaction = fake_interaction()
        with mock.patch.object(botHandler, '_run_in_background') as background:
            self.assertTrue(await self.tree().interaction_check(interaction))
            background.call_args.args[0].close()
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    async def test_reply_uses_followup_after_defer(self):
        interaction = fake_interaction(deferred=True)
        await botHandler.reply(interaction, 'hello')
        interaction.followup.send.assert_awaited_once_with(ephemeral=True, content='hello')
        interaction.response.send_message.assert_not_awaited()

    async def test_reply_sends_files(self):
        interaction = fake_interaction(deferred=True)
        attachment = object()
        await botHandler.reply(interaction, file=attachment)
        interaction.followup.send.assert_awaited_once_with(ephemeral=True, file=attachment)

    async def test_watchdog_reports_unanswered_command(self):
        interaction = fake_interaction(deferred=True)
        await botHandler._command_watchdog(interaction, 0)
        interaction.followup.send.assert_awaited_once_with(botHandler.COMMAND_TIMEOUT_MESSAGE, ephemeral=True)

    async def test_watchdog_is_silent_after_reply(self):
        interaction = fake_interaction(deferred=True)
        await botHandler.reply(interaction, 'done')
        await botHandler._command_watchdog(interaction, 0)
        interaction.followup.send.assert_awaited_once_with(ephemeral=True, content='done')
        self.assertNotIn(interaction.id, botHandler._answered_interactions)

    async def test_lifecycle_commands_get_longer_timeout(self):
        interaction = fake_interaction(command_name='restart_server')
        with mock.patch.object(botHandler, '_command_watchdog', new=mock.MagicMock()) as watchdog, \
                mock.patch.object(botHandler, '_run_in_background'):
            await self.tree().interaction_check(interaction)
        watchdog.assert_called_once_with(interaction, botHandler.LONG_COMMAND_TIMEOUT_SECONDS)

    async def test_command_error_is_reported_to_user(self):
        interaction = fake_interaction(deferred=True)
        error = discord.app_commands.AppCommandError('boom')
        with mock.patch.object(discord.app_commands.CommandTree, 'on_error', new=mock.AsyncMock()):
            await self.tree().on_error(interaction, error)
        interaction.followup.send.assert_awaited_once_with(ephemeral=True, content=botHandler.COMMAND_ERROR_MESSAGE)

    async def test_command_log_is_posted_in_background(self):
        interaction = fake_interaction()
        channel = mock.MagicMock()
        channel.send = mock.AsyncMock()
        with mock.patch.object(botHandler, 'log_message', return_value='logged'), \
                mock.patch.object(botHandler, 'CH_LOG', 'bot_log'), \
                mock.patch.object(botHandler.discord.utils, 'get', return_value=channel):
            botHandler.post_command_log(interaction)
            channel.send.assert_not_awaited()  # Not posted before the command continues
            await asyncio.gather(*botHandler._background_tasks)
        channel.send.assert_awaited_once_with('logged')


class CommandRegistrationTests(unittest.TestCase):
    def test_commands_register_and_never_respond_directly(self):
        source = (REPOSITORY_ROOT / 'botHandler.py').read_text(encoding='utf-8')
        body = source.split("@client.tree.command(name='bot_commands'", 1)[1]
        self.assertNotIn('interaction.response.', body)
        self.assertNotIn('await log_channel.send', body)

        captured = {}

        def fake_run(bot, token):
            captured['bot'] = bot

        with mock.patch.object(discord.ext.commands.Bot, 'run', new=fake_run):
            botHandler.run_discord_bot([])
        bot = captured['bot']
        self.assertIsInstance(bot.tree, botHandler.DeferringCommandTree)
        names = {command.name for command in bot.tree.get_commands()}
        self.assertEqual(len(names), 23)
        self.assertIn('restart_server', names)


if __name__ == '__main__':
    unittest.main()
