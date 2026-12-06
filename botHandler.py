#########################
# R8DIUM : Run8 Database for Integrated User Management
#
# Copyright (C) 2023, S. Joshua Stein, <s.joshua.stein@gmail.com>
#
# This file is part of the R8DIUM software tool suite.
#
# R8DIUM is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
#
# R8DIUM is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
# warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with R8DIUM.
# If not, see <https://www.gnu.org/licenses/>.
##########################
import datetime
import discord
from discord.ext import commands, tasks  # noqa
import asyncio  # noqa
import dbAccess
import msgHandler
import pathlib
import r8diumInclude
import serverControl
from run8EventMonitor import EventCursor, format_manual_restart, format_supervisor_event
from r8diumInclude import (TOKEN, BAN_SCAN_TIME, SOFTWARE_VERSION, CH_ADMIN, CH_LOG, R8SERVER_ADDR, R8SERVER_PORT,
                           R8SERVER_NAME, R8SERVER_LOG, R8SERVER_PATH, R8SERVER_SECURITY_FNAME, R8SERVER_WORLD_FNAME,
                           R8SERVER_INDUSTRY_FNAME, R8SERVER_HUMP_FNAME, R8SERVER_TRAFFIC_FNAME, DB_FILENAME,
                           R8SERVER_START_COMMAND, R8SERVER_STOP_COMMAND, R8SERVER_RESTART_COMMAND,
                           LOG_SCAN_TIME, INACT_DAYS, EXP_SCAN_TIME, UID_PURGE_TIME, BOT_STATUS, LOG_FILE, USER_DB,
                           RUN8_EVENT_LOG, RUN8_EVENT_STATE_FILE)
import tempfile
import zipfile

discord_char_limit = 1900
hsf_mtime = {}
run8_event_cursor = EventCursor(RUN8_EVENT_LOG, RUN8_EVENT_STATE_FILE) if RUN8_EVENT_LOG else None
tmp_filename = 'user_list.txt'  # File to hold long user list for sending to Discord (avoiding character limit)


USER_OPTION_TYPES = (discord.AppCommandOptionType.user.value, discord.AppCommandOptionType.mentionable.value)


def option_display_value(interaction, option) -> str:
    """Show a user option by name instead of its raw Discord ID (#146)."""
    value = option.get('value')
    if option.get('type') not in USER_OPTION_TYPES:
        return str(value)
    resolved = interaction.data.get('resolved', {})
    member = resolved.get('members', {}).get(str(value), {})
    user = resolved.get('users', {}).get(str(value), {})
    name = member.get('nick') or user.get('global_name') or user.get('username')
    return f'@{name}' if name else str(value)


def log_message(interaction) -> str:
    log_msg = f'**{interaction.user.name} ({interaction.user.display_name})** executed: `{interaction.command.name} '
    if 'options' in interaction.data:
        for parm in interaction.data['options']:
            log_msg += f'{option_display_value(interaction, parm)} '
        log_msg = log_msg[:-1]
    log_msg += f'` in channel: *{interaction.channel}*'
    msgHandler.write_log_file(log_msg)  # Write the same message to our local log file
    return log_msg


def run_discord_bot(ldb):
    from discord import app_commands
    from discord.ext import commands

    client = commands.Bot(command_prefix="!", intents=discord.Intents.all())

    @client.event
    async def on_ready():
        print(f'Discord bot [{client.user}] is starting')
        # Discord bot activity status
        if BOT_STATUS:
            await client.change_presence(activity=discord.Game(BOT_STATUS))
        # Populate the dict with current host file modification timestamps
        for filename in r8diumInclude.SECURITY_FILE:
            hsf_mtime[filename] = pathlib.Path(filename).stat().st_mtime

        msgHandler.write_log_file(f'------------------')
        msgHandler.write_log_file(f'R8DIUM [{SOFTWARE_VERSION}] starting')
        msgHandler.write_log_file(f'Discord bot [{client.user}] is now running')
        try:
            command_list = await client.tree.sync()
            print(f'Registered {len(command_list)} command(s)')
            msgHandler.write_log_file(f'Registered {len(command_list)} command(s)')
        except Exception as e:
            print(e)
        print(f'Starting banned user periodic checks')
        msgHandler.write_log_file(f'Starting banned user periodic checks')
        if not scan_banned_users.is_running():
            scan_banned_users.start(ldb)
        print(f'Starting log-in periodic checks')
        msgHandler.write_log_file(f'Starting log-in periodic checks')
        if not scan_logins.is_running():
            scan_logins.start(ldb)
        if int(INACT_DAYS) > 0:  # Not all server admins want to auto-expire users
            print(f'Starting expired user checks')
            msgHandler.write_log_file(f'Starting expired user checks')
            if not expire_users.is_running():
                expire_users.start(ldb)
        if int(UID_PURGE_TIME) > 0:  # Not all server admins want to purge UIDs from HostSecurity file
            print(f'Starting UID purge daemon')
            msgHandler.write_log_file(f'Starting UID purge daemon')
            if not clean_uids.is_running():
                clean_uids.start(ldb)
        if run8_event_cursor and not scan_run8_events.is_running():
            print('Starting Run8 unexpected-exit checks')
            msgHandler.write_log_file('Starting Run8 unexpected-exit checks')
            scan_run8_events.start()

    @client.event
    async def on_member_remove(member):
        try:
            if msgHandler.suspend_user(str(member.id), datetime.date.today(), 'Left discord server', ldb) < 0:
                return  # Not an R8DIUM user, nothing to do
            discord_name = dbAccess.get_element(str(member.id), dbAccess.discord_id, dbAccess.discord_name, ldb)
            msg = f' R8DIUM BOT has set {discord_name} to INACTIVE due to leaving server'
            msgHandler.write_log_file(msg)
            channel_names = [CH_ADMIN] + ([CH_LOG] if CH_LOG != 'none' else [])
            for channel_name in channel_names:
                channel = discord.utils.get(client.get_all_channels(), name=channel_name)
                if channel is not None:
                    await channel.send(msg)
        except Exception as error:  # Never let a departing member crash the event handler (#144)
            msgHandler.write_log_file(f'Error handling departure of member {member.id}: {error}')

    @tasks.loop(seconds=int(LOG_SCAN_TIME))
    async def scan_logins(ldb):
        for log_file in R8SERVER_LOG:
            write_db = False
            fp = open(log_file, 'r')
            for line in fp.readlines():
                if 'Name' in line and 'PW:' in line:  # This is a log in status message
                    lft_line = line.split(',')[0]  # Chunk up the line into useful parts
                    rt_line = line.split(',', 1)[1]  # Very fragile due to the dependency on the log file format
                    raw_date = lft_line.split(' ')[
                        0]  # This date shows up as YYYY-MM-DD which is different than how we store
                    parsed_date = datetime.datetime.strptime(raw_date, '%Y-%m-%d')
                    date = f'{parsed_date.month}/{parsed_date.day}/{parsed_date:%y}'
                    time = lft_line.split(' ')[1]
                    name = rt_line.split('Name:')[1].split('  PW:')[0]
                    pw = rt_line.split('PW:')[1].split('  UID:')[0]
                    uid = rt_line.split('UID:')[1].split('  IP:')[0]
                    ip = rt_line.split('::ffff:')[1].split(']:')[0]
                    #          print(f'{date} : {time} : {name} : {pw} : {uid} : {ip}')
                    last_login = dbAccess.get_element(pw, dbAccess.password, dbAccess.last_login, ldb)
                    if last_login == '':
                        last_login = '1/1/00'
                    # What to do if the password isn't found? Possible if the user changed pass in-between scans
                    # For now, just ignoring. Should eventually sync up
                    if last_login != -1:
                        log_date = datetime.datetime.strptime(date, '%m/%d/%y')
                        last_date = datetime.datetime.strptime(last_login, '%m/%d/%y')
                        if (log_date - last_date).days > 0:
                            dbAccess.set_element(pw, dbAccess.password, dbAccess.last_login, date, ldb)
                            dbAccess.set_element(pw, dbAccess.password, dbAccess.ip, ip, ldb)
                            dbAccess.set_element(pw, dbAccess.password, dbAccess.run8_name, name, ldb)
                            msg = f'Updating login info for ' \
                                  f'{dbAccess.get_element(pw, dbAccess.password, dbAccess.discord_name, ldb)} from ' \
                                  f'file {log_file}'
                            msgHandler.write_log_file(msg)
                            write_db = True
            if write_db:
                dbAccess.save_db(DB_FILENAME, ldb)
            fp.close()
        return

    @tasks.loop(seconds=15)
    async def scan_run8_events():
        try:
            for event, next_offset in run8_event_cursor.read_pending():
                message = format_supervisor_event(event) if event else None
                if message:
                    admin_channel = discord.utils.get(client.get_all_channels(), name=CH_ADMIN)
                    if admin_channel is None:
                        msgHandler.write_log_file(
                            f'Unable to report Run8 event: admin channel [{CH_ADMIN}] was not found'
                        )
                        return
                    await admin_channel.send(message)
                    msgHandler.write_log_file(message)
                run8_event_cursor.commit(next_offset)
        except (OSError, ValueError, discord.DiscordException) as error:
            msgHandler.write_log_file(f'Run8 event monitor error: {error}')

    @tasks.loop(minutes=int(EXP_SCAN_TIME))
    async def expire_users(ldb):
        today = datetime.datetime.today()
        today_str = datetime.datetime.strftime(today, '%m/%d/%y')
        for line in ldb:
            discord_id = line['discord_id']
            last_active = dbAccess.get_element(discord_id, dbAccess.discord_id, dbAccess.last_login, ldb)
            if last_active == '':   # Handling a blank last_active by comparing to today's date
                last_active = today_str
            diff = (today - datetime.datetime.strptime(last_active, '%m/%d/%y')).days
            if diff > int(INACT_DAYS) and \
                    dbAccess.get_element(discord_id, dbAccess.discord_id, dbAccess.active, ldb) != 'False':
                discord_name = dbAccess.get_element(discord_id, dbAccess.discord_id, dbAccess.discord_name, ldb)
                msg = f'Automated scan set user {discord_name} to INACTIVE; last login : {last_active}'
                msgHandler.write_log_file(msg)
                channel_id = discord.utils.get(client.get_all_channels(), name=CH_ADMIN).id
                admin_channel = client.get_channel(channel_id)
                await admin_channel.send(msg)
                if CH_LOG != 'none':
                    channel_id = discord.utils.get(client.get_all_channels(), name=CH_LOG).id
                    log_channel = client.get_channel(channel_id)
                    await log_channel.send(msg)
                msgHandler.expire_user(discord_id, today_str, ldb)
        return

    @tasks.loop(seconds=int(UID_PURGE_TIME))
    async def clean_uids(local_db):
        for filename in r8diumInclude.SECURITY_FILE:
            current_mtime = pathlib.Path(filename).stat().st_mtime
            if current_mtime != hsf_mtime[filename]:
                print(f'clean_uid daemon: purging HostSecurity file(s) of UIDs')
                msgHandler.write_log_file(f'clean_uid daemon: purging HostSecurity file(s) of UIDs')
                dbAccess.write_security_file(local_db, purge_uids=True)
                for key in hsf_mtime:
                    hsf_mtime[key] = pathlib.Path(filename).stat().st_mtime
                break

    @tasks.loop(seconds=int(BAN_SCAN_TIME))
    async def scan_banned_users(local_db):
        if type(local_db) is not list:  # local_db must be empty - showing as NoneType
            return
        for record in local_db:
            if record[dbAccess.banned] == 'True':
                if not msgHandler.check_ban_status(record[dbAccess.sid], local_db):
                    msg = f'Automated scan **unbanned** {record[dbAccess.discord_name]} due to ' \
                          f'time served ({record[dbAccess.ban_duration]} days)'
                    msgHandler.write_log_file(msg)
                    channel_id = discord.utils.get(client.get_all_channels(), name=CH_ADMIN).id
                    admin_channel = client.get_channel(channel_id)
                    await admin_channel.send(msg)
                    if CH_LOG != 'none':
                        channel_id = discord.utils.get(client.get_all_channels(), name=CH_LOG).id
                        log_channel = client.get_channel(channel_id)
                        await log_channel.send(msg)
                    msgHandler.unban_user(record[dbAccess.discord_id], 'Automated check', local_db)

    @client.tree.command(name='bot_commands', description=f'Show all commands available')
    async def bot_commands(interaction: discord.Interaction):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = ''
        command_list = await client.tree.fetch_commands()
        for command in command_list:
            response += f'**{command.name}** : *{command.description}*\n'
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='list_users', description=f'List all users in database')
    async def list_users(interaction: discord.Interaction):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.list_users(ldb)
        if len(response) > discord_char_limit:
            tf = open(tmp_filename, 'w')
            tf.write(response)
            tf.close()
            await interaction.response.send_message(file=discord.File(tmp_filename), ephemeral=True)  # noqa
        else:
            await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='read_notes',
                         description=f'Display all notes for user @id')
    @app_commands.describe(member='@id')
    async def read_notes(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = '* ' + msgHandler.show_notes(str(member.id), ldb).replace('|', '\n* ')
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='write_note',
                         description=f'write note about @id')
    @app_commands.describe(member='@id',
                           note='Note to add to user data')
    async def write_note(interaction: discord.Interaction, member: discord.Member, note: str):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.add_note(str(member.id), note, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='show_user',
                         description=f'Display all fields for user @id')
    @app_commands.describe(member='@id')
    async def show_user(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.show_user(str(member.id), ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='show_user_by_sid',
                         description=f'Display all fields for user server id <sid>')
    @app_commands.describe(sid='server id number')
    async def show_user_by_sid(interaction: discord.Interaction, sid: int):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.show_user_by_id(sid, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='add_user',
                         description=f'Add a new user <discord_id>')
    @app_commands.describe(member='@id')
    async def add_user(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        discord_name = await client.fetch_user(member.id)
        response = msgHandler.add_user(str(member.id), discord_name, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='change_role',
                         description=f'Set role <role_str> to user @id')
    @app_commands.describe(member='@id', role='role name')
    async def change_role(interaction: discord.Interaction, member: discord.Member, role: str):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.add_role(str(member.id), role, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='del_user',
                         description=f'Delete user @id')
    @app_commands.describe(member='@id')
    async def del_user(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.delete_user(str(member.id), ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='ban_user',
                         description=f'ban user @id <duration(days)> <reason(string)>')
    @app_commands.describe(member='@id',
                           duration='Length of ban in days',
                           reason='Reason for ban (short description)')
    async def ban_user(interaction: discord.Interaction, member: discord.Member, duration: int, reason: str):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if dbAccess.get_element(str(member.id), dbAccess.discord_id, dbAccess.banned, ldb) != 'True':
            response = msgHandler.ban_user(str(member.id), interaction.user.name, duration, reason, ldb)
            # Write a message on the admin channel letting other admins know a user has been banned
            admin_channel = discord.utils.get(interaction.guild.channels, name=CH_ADMIN)
            await admin_channel.send(response)
        else:
            response = f'*{member.name}* **is already banned** - ignoring request'
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='unban_user',
                         description=f'unban user @id')
    @app_commands.describe(member='@id')
    async def unban_user(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if dbAccess.get_element(str(member.id), dbAccess.discord_id, dbAccess.banned, ldb) != 'False':
            response = msgHandler.unban_user(str(member.id), interaction.user.name, ldb)
            # Write a message to the admin channel letting other admins know a user has been un-banned
            admin_channel = discord.utils.get(interaction.guild.channels, name=CH_ADMIN)
            await admin_channel.send(response)
        else:
            response = f'*{member.name}* is **not currently banned** - ignoring request'
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='reactivate_user',
                         description=f'reactivate user @id')
    @app_commands.describe(member='@id')
    async def reactivate_user(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if dbAccess.get_element(str(member.id), dbAccess.discord_id, dbAccess.active, ldb) != 'True':
            response = msgHandler.activate_user(str(member.id), interaction.user.name, ldb)
            # Write a message to the admin channel letting other admins know a user has been un-banned
            admin_channel = discord.utils.get(interaction.guild.channels, name=CH_ADMIN)
            await admin_channel.send(response)
        else:
            response = f'*{member.name}* is **already active** - ignoring request'
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='generate_pass',
                         description=f'Generate a new password for user @id')
    @app_commands.describe(member='@id')
    async def generate_pass(interaction: discord.Interaction, member: discord.Member):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.new_pass(str(member.id), ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='arb_read',
                         description=f'read value of field <field> of user @id')
    @app_commands.describe(member='@id',
                           field='Field name to show')
    async def arb_read(interaction: discord.Interaction, member: discord.Member, field: str):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = f'{field} : {msgHandler.read_field(str(member.id), field, ldb)}'
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='arb_write',
                         description=f'write value <val> to field <field> of user @id')
    @app_commands.describe(member='@id',
                           field='Field name to write to',
                           val='Value to write')
    async def arb_write(interaction: discord.Interaction, member: discord.Member, field: str, val: str = ''):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.write_field(str(member.id), field, val, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='arb_write_by_sid',
                         description=f'write value <val> to field <field> of user with server id <sid>')
    @app_commands.describe(sid='server id number',
                           field='Field name to write to',
                           val='Value to write')
    async def arb_write_by_sid(interaction: discord.Interaction, sid: int, field: str, val: str = ''):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.write_field_by_sid(sid, field, val, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    # The following commands are to be opened up to all Discord users who have access to your server
    @client.tree.command(name='show_password',
                         description=f'Display your Run8 server password in a message only you can see')
    async def show_password(interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        discord_name = await client.fetch_user(int(user_id))
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.show_pass(user_id, discord_name, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='refresh_pass',
                         description=f'Refresh your Run8 server password and display in a message only you can see')
    async def refresh_pass(interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        response = msgHandler.new_pass(user_id, ldb)
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='server_info',
                         description=f'Show the Run 8 server address and port')
    async def server_info(interaction: discord.Interaction):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        i = 0
        response = ''
        for server in R8SERVER_NAME:
            if i > 0:
                response += '----------------\n'
            response += (f'Server info for : **{server}** \n'
                         f'* address: **{R8SERVER_ADDR[i]}**\n'
                         f'* port:    **{R8SERVER_PORT[i]}**\n')
            i += 1
        await interaction.response.send_message(response, ephemeral=True)  # noqa

    @client.tree.command(name='restart_server', description=f'Kill Run8 server and restart')
    @app_commands.describe(sname='Server name to restart')
    async def restart_server(interaction: discord.Interaction, sname: str = ''):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if sname == '':
            sname = R8SERVER_NAME[0]
        # Find server parameters within server list
        if sname not in R8SERVER_NAME:
            response = f'Server name [{sname}] not known\n'
            response += 'Use "/server_info" for a list of valid server names.'
            await interaction.edit_original_response(content=response)
            return
        server_index = R8SERVER_NAME.index(sname)
        result = await asyncio.to_thread(
            serverControl.control_server,
            'restart',
            sname,
            R8SERVER_PATH[server_index],
            R8SERVER_START_COMMAND[server_index],
            R8SERVER_STOP_COMMAND[server_index],
            R8SERVER_RESTART_COMMAND[server_index],
        )
        response = result.message
        actor = f'{interaction.user.mention} ({interaction.user.display_name})'
        if result.success:
            admin_message = format_manual_restart(sname, actor, result.message)
            response += '\nAuto Dispatcher will engage automatically after all trains load.'
        else:
            admin_message = '\n'.join([
                '**Run8 manual restart failed**',
                f'Server: `{sname}`',
                f'Requested by: {actor}',
                f'Reason: {result.message}',
            ])
        await interaction.edit_original_response(content=response)
        admin_channel = discord.utils.get(interaction.guild.channels, name=CH_ADMIN)
        await admin_channel.send(admin_message)

    @client.tree.command(name='kill_server', description=f'Kill Run8 server')
    @app_commands.describe(sname='Server name to kill')
    async def kill_server(interaction: discord.Interaction, sname: str = ''):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if sname == '':
            sname = R8SERVER_NAME[0]
        # Find server parameters within server list
        if sname not in R8SERVER_NAME:
            response = f'Server name [{sname}] not known\n'
            response += 'Use "/server_info" for a list of valid server names.'
            await interaction.edit_original_response(content=response)
            return
        server_index = R8SERVER_NAME.index(sname)
        result = await asyncio.to_thread(
            serverControl.control_server,
            'stop',
            sname,
            R8SERVER_PATH[server_index],
            R8SERVER_START_COMMAND[server_index],
            R8SERVER_STOP_COMMAND[server_index],
            R8SERVER_RESTART_COMMAND[server_index],
        )
        response = result.message
        await interaction.edit_original_response(content=response)
        admin_channel = discord.utils.get(interaction.guild.channels, name=CH_ADMIN)
        await admin_channel.send(response)

    @client.tree.command(name='download_file', description=f'Download a configuration file from server')
    @app_commands.describe(fname='The name of the file to send [hump, industry, traffic, world]',
                           sname='Server name')
    async def download_file(interaction: discord.Interaction, fname: str, sname: str = ''):
        print('here in the send file')
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if sname == '':
            sname = R8SERVER_NAME[0]
        # Find server parameters within server list
        if sname not in R8SERVER_NAME:
            response = f'Server name [{sname}] not known\n'
            response += 'Use "/server_info" for a list of valid server names.'
            await interaction.response.send_message(response, ephemeral=True)  # noqa
            return
        server_index = R8SERVER_NAME.index(sname)
        eligible_files = {
            'hump': R8SERVER_HUMP_FNAME[server_index],
            'industry': R8SERVER_INDUSTRY_FNAME[server_index],
            'traffic': R8SERVER_TRAFFIC_FNAME[server_index],
            'world': R8SERVER_WORLD_FNAME[server_index],
        }
        requested_file = eligible_files.get(fname.lower())
        if requested_file is None:
            response = f'Filename "{fname}" not found\n'
            await interaction.response.send_message(response, ephemeral=True)  # noqa
            return
        if requested_file == '':
            response = f'**Error**: {fname} file not eligible for download.\n'
            await interaction.response.send_message(response, ephemeral=True)  # noqa
            return
        requested_file = pathlib.Path(requested_file)
        if not requested_file.is_file():
            response = f'**Error**: the configured {fname} file does not exist.\n'
            await interaction.response.send_message(response, ephemeral=True)  # noqa
            return

        if fname.lower() != 'world':
            await interaction.response.send_message(file=discord.File(str(requested_file)), ephemeral=True)  # noqa
            return

        source = pathlib.Path(requested_file)
        with tempfile.TemporaryDirectory(prefix='r8dium-world-') as temp_dir:
            archive = pathlib.Path(temp_dir) / 'Auto Save World.zip'
            with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zip_file:
                zip_file.write(source, arcname='Auto Save World.xml')
            await interaction.response.send_message(file=discord.File(str(archive)), ephemeral=True)  # noqa

    @client.tree.command(name='admin_file_download', description=f'Download admin files from server')
    @app_commands.describe(fname='The name of the file to send [database, log, r8dium_log, security]',
                           sname='Server name')
    async def admin_file_download(interaction: discord.Interaction, fname: str, sname: str = ''):
        if CH_LOG != 'none':
            log_channel = discord.utils.get(interaction.guild.channels, name=CH_LOG)  # return channel id from name
            await log_channel.send(log_message(interaction))
        if sname == '':
            sname = R8SERVER_NAME[0]
        # Find server parameters within server list
        if sname not in R8SERVER_NAME:
            response = f'Server name [{sname}] not known\n'
            response += 'Use "/server_info" for a list of valid server names.'
            await interaction.response.send_message(response, ephemeral=True)  # noqa
            return
        else:
            if fname.lower() == 'security':
                spath = R8SERVER_SECURITY_FNAME[R8SERVER_NAME.index(sname)]
            elif fname.lower() == 'log':
                spath = R8SERVER_LOG[R8SERVER_NAME.index(sname)]
            elif fname.lower() == 'r8dium_log':
                spath = LOG_FILE + '.log'
            elif fname.lower() == 'database':
                spath = USER_DB + '.csv'
            else:
                response = f'Filename "{fname}" not found\n'
                await interaction.response.send_message(response, ephemeral=True)  # noqa
                return
            if spath == '':
                response = f'**Error**: {fname} file not eligible for download.\n'
                await interaction.response.send_message(response, ephemeral=True)  # noqa
                return
        await interaction.response.send_message(file=discord.File(spath), ephemeral=True)  # noqa

    client.run(TOKEN)
