import event_calendar as EC
import time_utils as TU

import discord
from discord import app_commands
import typing
import os
import os.path
import pickle
from datetime import date as date_cls, datetime, time, timedelta
import logging
import random
import re
import edit_distance

import json

TANK = 'Tank'
DPS = 'DPS'
SUPPORT = 'Support'
ROLES = [TANK, DPS, SUPPORT]

MODE_5V5_RQ = '5v5 Role Queue'
MODE_6V6_RQ = '6v6 Role Queue'
MODE_6V6_OQ = '6v6 Open Queue'
COMP_MODES = [MODE_5V5_RQ, MODE_6V6_RQ, MODE_6V6_OQ]
DEFAULT_COMP_MODE = MODE_5V5_RQ
ROLE_QUEUE_MODES = {MODE_5V5_RQ, MODE_6V6_RQ}
OPEN_QUEUE_MODES = {MODE_6V6_OQ}

# Load maps, heroes, and stadium heroes constants from human-readable JSON
with open('data/overwatch_data.json', 'r', encoding='utf-8') as f:
    _ow_data = json.load(f)

MAPS = _ow_data['MAPS']
HEROES = _ow_data['HEROES']
STADIUM_HEROES = _ow_data['STADIUM_HEROES']


# Move this to a central util file.
def customEditDistance(v1, v2):
    # TODO Update each call location to use different options.
    options = edit_distance.Options(
        edit_distance_type = edit_distance.Options.WORD,
        char_distance_type = edit_distance.Options.CHAR_KEYBORAD_DISTANCE,
        ignore_case = True,
    )
    return edit_distance.compute(v1, v2, options)



def formatNum(v, digits = 2):
    sv = str(v)
    if len(sv) >= digits:
        return sv
    return  ' ' * (digits - len(sv)) + sv

def getMap(map):
    if map not in MAPS:
        best_match = None
        best_ed = None
        for m in MAPS:
            m_ed = customEditDistance(map, m)
            if best_match is None or m_ed < best_ed:
                best_match = m
                best_ed = m_ed
        map = best_match
    return map


def getHero(hero):
    if hero not in HEROES:
        best_match = None
        best_ed = None
        for h, _ in HEROES.items():
            h_ed = customEditDistance(hero, h)
            if best_match is None or h_ed < best_ed:
                best_match = h
                best_ed = h_ed
        hero = best_match
    return hero


DATE_REGEX = re.compile(
    r'^(?P<month>\d{1,2})\/(?P<day>\d{1,2})(?:\/(?P<year>\d{2}|\d{4}))?$')


def get_pacific_date(dt):
    if dt is None:
        return None
    if getattr(dt, 'tzinfo', None) is not None:
        return TU.to_tz(dt).date()
    return dt.date()


def parseDate(date_str, base_dt=None):
    """
    Parses a date string in MM/DD(/YYYY)? format.
    Returns (date_obj, dt_obj, error_msg).
    If parsing succeeds, error_msg is None.
    If parsing fails, date_obj and dt_obj are None, and error_msg contains the error message.
    """
    if not isinstance(date_str, str):
        return None, None, 'Invalid date format!'

    if base_dt is None:
        base_dt = TU.now()

    date_match = DATE_REGEX.match(date_str.strip())
    if date_match is None:
        return None, None, 'Invalid date format!'

    month = int(date_match.group('month'))
    day = int(date_match.group('day'))
    year = date_match.group('year')

    if year is not None:
        year = int(year)
        if year < 100:
            year += 2000
    else:
        year = base_dt.date().year

    try:
        parsed_date = date_cls(year, month, day)
        parsed_dt = TU.combine_in_tz(parsed_date, base_dt.time())
        return parsed_date, parsed_dt, None
    except ValueError:
        return None, None, 'Invalid date!'


OW_TRACKER_FILENAME = 'data/ow_tracker.pickle'
SEASON_FILENAME = 'data/season.pickle'
HERO_CHALLENGE_FILENAME = 'data/hero_challenge.pickle'

AUTOCOMPLETE_LIMIT = 25


class OwTrackerDiscordCommands(app_commands.Group):
    RESULT_CHOICES = [
        app_commands.Choice(name=result, value=result)
        for result in ['Win', 'Loss', 'Draw']
    ]

    MODE_CHOICES = [
        app_commands.Choice(name=mode, value=mode)
        for mode in COMP_MODES
    ]

    def __init__(self, ow_tracker_manager, *args, **kwargs):
        super(OwTrackerDiscordCommands, self).__init__(name='ow-tracker',
                                                       *args,
                                                       **kwargs)

        self.ow_tracker_manager = ow_tracker_manager

    MAP_CHOICES = [app_commands.Choice(name=map, value=map) for map in MAPS]

    async def map_autocomplete(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        map_choices = list(OwTrackerDiscordCommands.MAP_CHOICES)

        # Get the edit distance between the current string and map name.
        map_edit_distance = {
            map: customEditDistance(map, current)
            for map in MAPS
        }

        # Sort maps by edit distance
        map_choices.sort(
            key=lambda map: (map_edit_distance[map.value], map.value))

        if len(map_choices) > AUTOCOMPLETE_LIMIT:
            map_choices = map_choices[:AUTOCOMPLETE_LIMIT]

        return map_choices

    HERO_CHOICES = [
        app_commands.Choice(name=hero, value=hero)
        for hero, _ in HEROES.items()
    ]

    async def hero_autocomplete_with_role(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        role = self.ow_tracker_manager.getSelectedRoleForAutocomplete(
            interaction.user.id)
        return self._get_hero_autocomplete_choices(interaction.user.id,
                                                   current,
                                                   role=role)

    async def hero_autocomplete(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        return self._get_hero_autocomplete_choices(interaction.user.id,
                                                   current,
                                                   role=None)

    def _get_hero_autocomplete_choices(
            self,
            user_id,
            current: str,
            role: typing.Optional[str] = None
    ) -> typing.List[app_commands.Choice[str]]:
        hero_choices = [
            v for v in OwTrackerDiscordCommands.HERO_CHOICES
            if role is None or HEROES[v.value] == role
        ]

        # Get the edit distance between the current string and heroes. Subtract
        # out the difference between the hero name and current string to account
        # for extra characters.
        hero_edit_distance = {
            hero: customEditDistance(hero, current)
            for hero, _ in HEROES.items()
        }

        # Get the usage rate of the heroes
        hero_usage = self.ow_tracker_manager.getHeroUsage(user_id)

        # The heroes are sorted by (hero edit distance ascending, hero usage descending, hero name ascending)
        hero_choices.sort(key=lambda hero: (hero_edit_distance[
            hero.value], -hero_usage.get(hero.value, 0.0), hero.value))

        if len(hero_choices) > AUTOCOMPLETE_LIMIT:
            hero_choices = hero_choices[:AUTOCOMPLETE_LIMIT]

        return hero_choices

    async def stadium_hero_autocomplete(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        hero_choices = [
            v for v in OwTrackerDiscordCommands.HERO_CHOICES
            if v.value in STADIUM_HEROES.keys()
        ]

        # Get the edit distance between the current string and heroes.
        hero_edit_distance = {
            hero: customEditDistance(hero, current)
            for hero, _ in STADIUM_HEROES.items()
        }

        # The heroes are sorted by (hero edit distance ascending, hero name ascending)
        hero_choices.sort(key=lambda hero: (hero_edit_distance[hero.value], hero.value))

        if len(hero_choices) > AUTOCOMPLETE_LIMIT:
            hero_choices = hero_choices[:AUTOCOMPLETE_LIMIT]

        return hero_choices

    async def power_autocomplete(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        current_hero = interaction.namespace['hero']
        logging.info(f'power_autocomplete: interaction.namespace["hero"] = "{current_hero}"')

        if current_hero in STADIUM_HEROES:
            powers = [power for power in STADIUM_HEROES[current_hero]]
        else:
            powers = [power for _, powers in STADIUM_HEROES for power in powers]


        power_choices = [
            app_commands.Choice(name=power, value=power)
            for power in powers
        ]
        power_edit_distances = {
            power: customEditDistance(power, current)
            for power in powers
        }

        power_choices.sort(key=lambda power: (power_edit_distances[power.value], power.value))

        if len(power_choices) > AUTOCOMPLETE_LIMIT:
            power_choices = power_choices[:AUTOCOMPLETE_LIMIT]

        return power_choices

    def _resolve_mode_arg(self, user_id, mode, fallback_to_default=True):
        if mode is not None:
            return mode.value if isinstance(mode, app_commands.Choice) else mode
        if fallback_to_default:
            return self.ow_tracker_manager.getCompMode(user_id)
        return None

    @app_commands.command(name='add-win', description='Record win')
    @app_commands.describe(
        map='Map the game was played on.',
        hero=
        'Main hero played on the map. (Use add-hero to add additional heroes to this game)',
        percent='Percent of the map where this hero was played.',
        mode=
        'Comp mode for this game. Carries over from your previous game today; required for the first game of the day.')
    @app_commands.choices(mode=MODE_CHOICES)
    @app_commands.autocomplete(map=map_autocomplete, hero=hero_autocomplete)
    async def add_win(self,
                      interaction: discord.Interaction,
                      map: str,
                      hero: str,
                      percent: typing.Optional[float] = 1.0,
                      mode: typing.Optional[app_commands.Choice[str]] = None):
        await self._createAndAddGame(interaction, OverwatchGame.WIN, map, hero,
                                     percent, mode)

    @app_commands.command(name='add-loss', description='Record lose')
    @app_commands.describe(
        map='Map the game was played on.',
        hero=
        'Main hero played on the map. (Use add-hero to add additional heroes to this game)',
        percent='Percent of the map where this hero was played.',
        mode=
        'Comp mode for this game. Carries over from your previous game today; required for the first game of the day.')
    @app_commands.choices(mode=MODE_CHOICES)
    @app_commands.autocomplete(map=map_autocomplete, hero=hero_autocomplete)
    async def add_loss(self,
                       interaction: discord.Interaction,
                       map: str,
                       hero: str,
                       percent: typing.Optional[float] = 1.0,
                       mode: typing.Optional[app_commands.Choice[str]] = None):
        await self._createAndAddGame(interaction, OverwatchGame.LOSS, map, hero,
                                     percent, mode)

    @app_commands.command(name='add-draw', description='Record draw')
    @app_commands.describe(
        map='Map the game was played on.',
        hero=
        'Main hero played on the map. (Use add-hero to add additional heroes to this game)',
        percent='Percent of the map where this hero was played.',
        mode=
        'Comp mode for this game. Carries over from your previous game today; required for the first game of the day.')
    @app_commands.choices(mode=MODE_CHOICES)
    @app_commands.autocomplete(map=map_autocomplete, hero=hero_autocomplete)
    async def add_draw(self,
                       interaction: discord.Interaction,
                       map: str,
                       hero: str,
                       percent: typing.Optional[float] = 1.0,
                       mode: typing.Optional[app_commands.Choice[str]] = None):
        await self._createAndAddGame(interaction, OverwatchGame.DRAW, map, hero,
                                     percent, mode)

    async def _createAndAddGame(self, interaction, result, map, hero, percent,
                                mode):
        game_mode = self._resolve_mode_arg(interaction.user.id, mode)
        if game_mode is None:
            await interaction.response.send_message(
                'No comp mode is currently set for today. Please specify a mode when adding this game (or set one with update-mode).',
                ephemeral=True)
            return

        await self._addGame(
            interaction,
            OverwatchGame(
                result, map, hero, percent,
                self.ow_tracker_manager.getSeason(interaction.user.id),
                mode=game_mode))

    async def _addGame(self, interaction, new_game):
        latest_game = self.ow_tracker_manager.addGame(interaction.user.id,
                                                      new_game)
        message = 'Game added.\n' + self._getRecentResultMessage(
            interaction.user.id,
            num_days=7) + '\nAdded Game:\n' + latest_game.msgStr()

        await interaction.response.send_message(message, ephemeral=True)

    def _getRecentResultMessage(self, user_id, num_days=7):
        session_games = self.ow_tracker_manager.getGamesFromPastDays(
            user_id, num_days=1)
        total_games = self.ow_tracker_manager.getGamesFromPastDays(
            user_id, num_days=num_days)

        #  Today's Results     |   Recent Results (k days)
        # -------------------------------------------------
        #  Total -> XX-XX-XX   |   Total -> X-X-X
        #  Tank  -> X-X-X      |   Tank  -> X-X-X
        #  DPS   -> X-X-X      |   DPS   -> X-X-X
        #  Supp  -> X-X-X      |   Supp  -> X-X-X
        #
        # Weekly Goal:   XX out of XX games played
        # Weekly Streak: XX week active streak

        session_header = 'Today\'s Results'
        session_lines = self._getSummaryMessageByLine(session_games)

        total_header = 'Recent Results ({} days)'.format(num_days)
        total_lines = self._getSummaryMessageByLine(total_games)

        session_width = max(map(len, [session_header] + session_lines))

        joiner = '   |   '

        header = ' ' + session_header + ' ' * (
            session_width - len(session_header)) + joiner + total_header
        lines = [
            ' ' + sl + ' ' * (session_width - len(sl)) + joiner + tl
            for sl, tl in zip(session_lines, total_lines)
        ]

        msg = '\n'.join(['```', header, '-' * (len(header) + 1)] + lines + ['```'])

        weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(user_id)
        if weekly_tracker is not None:
            current_week = weekly_tracker.getCurrentWeek()
            msg += '\n\n```\n' + current_week.getGoalTable()

            active_streak = weekly_tracker.getActiveStreak()
            if active_streak <= 0:
                msg += '\nWeekly Streak: No active streak```'
            elif active_streak == 1:
                msg += '\nWeekly Streak: 1 week active streak```'
            else:
                msg += '\nWeekly Streak: ' + str(active_streak) + ' weeks active streak```'
        else:
            msg += '\n\n```Weekly Goal NOT SET!!!```'

        return msg

    def _getSummaryMessageByLine(self, games):
        overall_result = {result: 0 for result in OverwatchGame.RESULTS}
        result_by_role = {(role, result): 0
                          for role in ROLES
                          for result in OverwatchGame.RESULTS}
        for game in games:
            overall_result[game.result] += 1
            if (game.role, game.result) in result_by_role:
                result_by_role[(game.role, game.result)] += 1

        return [
            'Total -> {}-{}-{}'.format(overall_result[OverwatchGame.WIN],
                                       overall_result[OverwatchGame.LOSS],
                                       overall_result[OverwatchGame.DRAW]),
            'Tank  -> {}-{}-{}'.format(
                result_by_role[(TANK, OverwatchGame.WIN)],
                result_by_role[(TANK, OverwatchGame.LOSS)],
                result_by_role[(TANK, OverwatchGame.DRAW)]),
            'DPS   -> {}-{}-{}'.format(
                result_by_role[(DPS, OverwatchGame.WIN)],
                result_by_role[(DPS, OverwatchGame.LOSS)],
                result_by_role[(DPS, OverwatchGame.DRAW)]),
            'Supp  -> {}-{}-{}'.format(
                result_by_role[(SUPPORT, OverwatchGame.WIN)],
                result_by_role[(SUPPORT, OverwatchGame.LOSS)],
                result_by_role[(SUPPORT, OverwatchGame.DRAW)])
        ]

    def _getSummaryMessage(self, games):
        lines = self._getSummaryMessageByLine(games)
        return '```\n' + '\n'.join(lines) + '\n```'

    @app_commands.command(name='add-hero',
                          description='Add extra hero info to latest game')
    @app_commands.describe(
        hero='Additional hero played on the map.',
        percent='Percent of the map where this hero was played.')
    @app_commands.autocomplete(hero=hero_autocomplete_with_role)
    async def add_hero(self, interaction: discord.Interaction, hero: str,
                       percent: float):
        result = self.ow_tracker_manager.addHeroToSelectedGame(
            interaction.user.id, hero, percent)
        message = ''
        if result is not None:
            message = 'Hero successful appending to last game.\n' + result.msgStr(
            )
        else:
            message = 'Unable able to add hero to last game'
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(name='list-recent-games',
                          description='Stats on recent results.')
    @app_commands.describe(
        num_games='Number of games to show.',
        mode='Optional comp mode filter. If not set, includes all comp modes.')
    @app_commands.choices(mode=MODE_CHOICES)
    async def list_recent_games(
            self,
            interaction: discord.Interaction,
            num_games: typing.Optional[int] = 10,
            mode: typing.Optional[app_commands.Choice[str]] = None):
        if num_games < 1:
            num_games = 1

        mode_val = self._resolve_mode_arg(interaction.user.id,
                                          mode,
                                          fallback_to_default=False)
        recent_games_with_indices = self.ow_tracker_manager.getRecentGamesWithIndices(
            interaction.user.id, num_games=num_games, mode=mode_val)
        recent_games = [game for _, game in recent_games_with_indices]

        if mode_val is not None:
            message = 'Results (W-L-D) of the {} {} game(s):\n'.format(
                len(recent_games), mode_val)
        else:
            message = 'Results (W-L-D) of the {} game(s):\n'.format(
                len(recent_games))
        message += self._getSummaryMessage(recent_games)

        for game_ind, game in reversed(recent_games_with_indices):
            message += '\nGame {}'.format(game_ind) + game.msgStr()

        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='select-recent-game',
        description=
        'Changes the selected game which can be editted by "update-game" and "add-hero" commands.'
    )
    @app_commands.describe(
        game_ind=
        'Index of the game to select. Use "list-recent-games" to see recent games with index.'
    )
    async def select_recent_game(self, interaction: discord.Interaction,
                                 game_ind: int):
        new_selected_game = self.ow_tracker_manager.selectGame(
            interaction.user.id, game_ind)
        if new_selected_game is None:
            message = 'Invalid "game_ind" specified'
        else:
            message = 'Selected game is now:\n' + new_selected_game.msgStr()

        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='update-game',
        description=
        'Update selected game. Use "select-recent-game" to select a recent game.'
    )
    @app_commands.describe(
        result='Result of the match.',
        map='Map the game was played on.',
        hero=
        'Main hero played on the map. (Use add-hero to add additional heroes to this game)',
        percent='Percent of the map where this hero was played.',
        season='Season the game was played in.',
        mode='Comp mode the game was played in.')
    @app_commands.choices(result=RESULT_CHOICES, mode=MODE_CHOICES)
    @app_commands.autocomplete(map=map_autocomplete, hero=hero_autocomplete)
    async def update_game(
            self,
            interaction: discord.Interaction,
            result: typing.Optional[app_commands.Choice[str]] = None,
            map: typing.Optional[str] = None,
            hero: typing.Optional[str] = None,
            percent: typing.Optional[float] = 1.0,
            season: typing.Optional[int] = None,
            mode: typing.Optional[app_commands.Choice[str]] = None):
        if result is not None:
            result = result.value if isinstance(result, app_commands.Choice) else result
        mode_val = self._resolve_mode_arg(interaction.user.id,
                                          mode,
                                          fallback_to_default=False)

        updated_game = self.ow_tracker_manager.updateGame(
            interaction.user.id, result, map, hero, percent, season,
            mode=mode_val)

        if updated_game is None:
            message = 'Unable to update game.'
        else:
            message = 'Game updated to:\n' + updated_game.msgStr()

        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='update-season',
        description=
        'Updates the season for anyone new games. If no arg is given, then the current value will be printed.'
    )
    @app_commands.describe(
        season=
        'Value to update the tracked season to. If not given, the current tracked value.'
    )
    async def update_season(self,
                            interaction: discord.Interaction,
                            season: typing.Optional[int] = None):
        if season is not None:
            self.ow_tracker_manager.updateSeason(interaction.user.id, season)

        message = 'Tracker will set new games to season {}'.format(
            self.ow_tracker_manager.getSeason(interaction.user.id))
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='update-mode',
        description=
        'Updates the default comp mode for new games. If no arg is given, the current mode will be printed.'
    )
    @app_commands.describe(
        mode=
        'Comp mode to set as default for new games. If not given, prints the current mode.'
    )
    @app_commands.choices(mode=MODE_CHOICES)
    async def update_mode(
            self,
            interaction: discord.Interaction,
            mode: typing.Optional[app_commands.Choice[str]] = None):
        if mode is not None:
            mode_val = self._resolve_mode_arg(interaction.user.id,
                                              mode,
                                              fallback_to_default=False)
            self.ow_tracker_manager.updateCompMode(interaction.user.id,
                                                   mode_val)

        current_mode = self.ow_tracker_manager.getCompMode(interaction.user.id)
        if current_mode is None:
            message = 'No comp mode is currently set for today. Specify a mode on your next game or with update-mode.'
        else:
            message = 'Tracker will set new games to mode {}'.format(
                current_mode)
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='hero-usage-stats',
        description=
        'Output stats about hero usage and winrate for the last 3 seasons.')
    @app_commands.describe(
        include_zero_gp_heroes=
        'Whether or not to include heroes with zero games played. False by default.',
        num_heroes='Maximum number of heroes PER ROLE to display.',
        mode='Optional comp mode filter. If not set, includes all comp modes.')
    @app_commands.choices(mode=MODE_CHOICES)
    async def hero_usage_stats(
            self,
            interaction: discord.Interaction,
            include_zero_gp_heroes: typing.Optional[bool] = False,
            num_heroes: typing.Optional[int] = None,
            mode: typing.Optional[app_commands.Choice[str]] = None):
        # Tank --> GP XX, WLD WW.W-LL.L-DD.D
        # -----------------------------------------
        # Hero #1 --> GP XX, R WW.W-LL.L-DD.D
        # ...
        # -----------------------------------------
        #
        # DPS --> GP XX, WLD WW-LL-DD
        # -----------------------------------------
        # Hero #1 --> GP XX, R WW.W-LL.L-DD.D
        # ...
        # -----------------------------------------
        #
        # Support --> GP XX, WLD WW-LL-DD
        # -----------------------------------------
        # Hero #1 --> GP XX, R WW.W-LL.L-DD.D
        # ...
        # -----------------------------------------
        mode_val = self._resolve_mode_arg(interaction.user.id,
                                          mode,
                                          fallback_to_default=False)
        hero_usage = self.ow_tracker_manager.getHeroUsage(interaction.user.id,
                                                          mode=mode_val)
        hero_usage_by_result = self.ow_tracker_manager.getHeroUsageByResult(
            interaction.user.id, mode=mode_val)

        num_format = lambda v: '{:.2f}'.format(v).rstrip('0').rstrip('.')

        lines = []
        for role in ROLES:
            gp_role = sum(
                hero_usage.get(h, 0.0) for h, r in HEROES.items() if r == role)
            result_role = {
                result: sum(
                    hero_usage_by_result.get(h, {result: 0.0})[result]
                    for h, r in HEROES.items() if r == role)
                for result in OverwatchGame.RESULTS
            }

            rows = []
            for hero, hr in HEROES.items():
                if hr != role:
                    continue

                if not include_zero_gp_heroes and hero_usage.get(hero,
                                                                 0.0) <= 0.0:
                    continue

                rows.append(
                    (hero, hero_usage.get(hero, 0.0),
                     hero_usage_by_result.get(
                         hero, {OverwatchGame.WIN: 0.0})[OverwatchGame.WIN],
                     hero_usage_by_result.get(
                         hero, {OverwatchGame.LOSS: 0.0})[OverwatchGame.LOSS],
                     hero_usage_by_result.get(
                         hero, {OverwatchGame.DRAW: 0.0})[OverwatchGame.DRAW]))

            # Sort heroes by (usage descending, name ascending)
            rows.sort(key=lambda vs: (-vs[1], vs[0]))

            if num_heroes is not None and len(rows) > num_heroes:
                rows = rows[:num_heroes]

            # Format each value
            rows = [(h, num_format(u), num_format(w), num_format(l),
                     num_format(d)) for i, (h, u, w, l, d) in enumerate(rows)]

            if len(rows) > 0:
                # Add padding to make each row evenly spaced
                max_row_size = [max(len(r[i]) for r in rows) for i in range(2)]
                rows = [(row[0] + ' ' * (max_row_size[0] - len(row[0])),
                         ' ' * (max_row_size[1] - len(row[1])) + row[1],
                         row[2], row[3], row[4]) for row in rows]

                lines.append('{0} -> GP {1}, WLD {2}-{3}-{4}'.format(
                    role, num_format(gp_role),
                    num_format(result_role[OverwatchGame.WIN]),
                    num_format(result_role[OverwatchGame.LOSS]),
                    num_format(result_role[OverwatchGame.DRAW])))
                lines.append('-')

                for vs in rows:
                    lines.append(' {} -> GP {}, WLD {}-{}-{}'.format(*vs))
                lines.append('-')
                lines.append('')

        if not lines:
            if mode_val is not None:
                message = 'No hero usage stats found for {}.'.format(mode_val)
            else:
                message = 'No hero usage stats found.'
            await interaction.response.send_message(message, ephemeral=True)
            return

        max_len = max(len(line) for line in lines)
        for i in range(len(lines)):
            if lines[i] == '-':
                lines[i] = '-' * (max_len)

        prefix = 'Hero usage stats ({}):\n'.format(
            mode_val) if mode_val is not None else ''
        message = prefix + '```\n' + '\n'.join(lines) + '```'
        if len(message) >= 2000:
            message = 'Result is too large, use the "num_heroes" arg to decrease size of the result.'
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='weekly-goal',
        description=
        'Set or get the number of games for the weekly goal.')
    @app_commands.describe(
        new_weekly_goal='The value for the totla number of games for the new goal. If not set, then the current weekly goal will be returned and the other inputs will be ignored.',
        new_comp_goal='The value for the number of Competitive games for the new goal.',
        new_stadium_goal='The value for the number of Stadium games for the new goal.',
        new_tank_goal='The value for the number of Tank games for the new goal.',
        new_dps_goal='The value for the number of DPS games for the new goal.',
        new_support_goal='The value for the number of Support games for the new goal.',
        skip='Whether to skip the current week\'s goal (True/False). If specified, updates the skip status.',
        date='The date of the week in MM/DD or MM/DD/YYYY format. If specified, sets or gets the goal for that week.'
    )
    async def weekly_goal(
        self,
        interaction: discord.Interaction,
        new_weekly_goal: typing.Optional[int] = None,
        new_comp_goal: typing.Optional[int] = None,
        new_stadium_goal: typing.Optional[int] = None,
        new_tank_goal: typing.Optional[int] = None,
        new_dps_goal: typing.Optional[int] = None,
        new_support_goal: typing.Optional[int] = None,
        skip: typing.Optional[bool] = None,
        date: typing.Optional[str] = None
    ):
        target_date = None
        if date is not None:
            target_date, _, err = parseDate(date)
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return

        # If user didn't include a new_weekly_goal parameter, just update skip (if provided) and return goal.
        if new_weekly_goal is None:
            if target_date is not None:
                weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(interaction.user.id)
                if weekly_tracker is None:
                    await interaction.response.send_message(f'No week found matching date {date}.', ephemeral=True)
                    return
                target_week = weekly_tracker.getWeekForDate(target_date)
                if target_week is None:
                    await interaction.response.send_message(f'No week found matching date {date}.', ephemeral=True)
                    return

                if skip is not None:
                    target_week.skipped = skip
                    self.ow_tracker_manager.saveTrackersToFile()

                week_start_str = get_pacific_date(target_week.start).strftime("%m/%d/%Y")
                week_goal = target_week.goal
                if week_goal is None or getattr(week_goal, 'total', None) is None:
                    message = f'Weekly goal for week of {week_start_str} is not set.'
                else:
                    table_str = week_goal.displayTable() if hasattr(week_goal, 'displayTable') else Goal(week_goal).displayTable()
                    message = f'```Weekly goal for week of {week_start_str} is:\n{table_str}```'
                    if getattr(target_week, 'skipped', False):
                        message += f'\n*Note: Week of {week_start_str}\'s goal is SKIPPED.*'

                if skip is not None:
                    message = f'Skip status updated to {skip}. {message}'

                await interaction.response.send_message(message, ephemeral=True)
                return

            if skip is not None:
                self.ow_tracker_manager.setWeeklyGoal(interaction.user.id, skip=skip)

            current_weekly_goal = self.ow_tracker_manager.getWeeklyGoal(interaction.user.id)

            if current_weekly_goal is None or getattr(current_weekly_goal, 'total', None) is None:
                message = 'Weekly goal is not set.'
            else:
                table_str = current_weekly_goal.displayTable() if hasattr(current_weekly_goal, 'displayTable') else Goal(current_weekly_goal).displayTable()
                message = f'```Weekly goal is:\n{table_str}```'
                weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(interaction.user.id)
                if weekly_tracker is not None:
                    cw = weekly_tracker.getCurrentWeek()
                    if cw is not None and getattr(cw, 'skipped', False):
                        message += '\n*Note: Current week\'s goal is SKIPPED.*'

            if skip is not None:
                message = f'Skip status updated to {skip}. {message}'

            await interaction.response.send_message(message, ephemeral=True)
            return

        # If the user set a new goal, then update their tracker.
        goal_obj = Goal(new_weekly_goal,
                        comp = new_comp_goal,
                        stadium = new_stadium_goal,
                        tank = new_tank_goal,
                        dps = new_dps_goal,
                        support = new_support_goal)

        if target_date is not None:
            weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(interaction.user.id)
            if weekly_tracker is None:
                await interaction.response.send_message(f'No week found matching date {date}.', ephemeral=True)
                return
            target_week = weekly_tracker.getWeekForDate(target_date)
            if target_week is None:
                await interaction.response.send_message(f'No week found matching date {date}.', ephemeral=True)
                return

            self.ow_tracker_manager.setWeeklyGoal(interaction.user.id, new_weekly_goal=goal_obj, skip=skip, target_date=target_date)
            week_start_str = get_pacific_date(target_week.start).strftime("%m/%d/%Y")
            message = f'Weekly goal for week of {week_start_str} updated to {new_weekly_goal} games.'
            if skip is not None:
                message += f' Skip status updated to {skip}.'
            await interaction.response.send_message(message, ephemeral=True)
            return

        self.ow_tracker_manager.setWeeklyGoal(interaction.user.id, new_weekly_goal=goal_obj, skip=skip)
        message = f'Weekly goal updated to {new_weekly_goal} games.'
        if skip is not None:
            message += f' Skip status updated to {skip}.'
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name='recompute-weekly-goals',
        description='Recompute what games are in what weeks in the weekly tracker.')
    async def recompute_weekly_goals(self, interaction: discord.Interaction):
        self.ow_tracker_manager.recomputeWeeklyGoals(interaction.user.id)

        weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(interaction.user.id)
        if weekly_tracker is not None:
            current_week = weekly_tracker.getCurrentWeek()
            msg = 'Current weekly progress:'
            msg += '\n```\n' + current_week.getGoalTable() + '\n```'

            active_streak = weekly_tracker.getActiveStreak()
            if active_streak <= 0:
                msg += '\nActive Streak: No active streak'
            elif active_streak == 1:
                msg += '\nActive Streak: 1 week active streak'
            else:
                msg += '\nActive Streak: ' + str(active_streak) + ' weeks active streak'

            longest_streak = weekly_tracker.getLongestStreak()
            if longest_streak <= 0:
                msg += '\nLongest Streak: No longest streak'
            elif active_streak == 1:
                msg += '\nLongest Streak: 1 week longest streak'
            else:
                msg += '\nLongest Streak: ' + str(longest_streak) + ' weeks longest streak'
        else:
            msg = 'Weekly goal is not being tracked.'

        # Send a message on the impact of the update!
        await interaction.response.send_message(msg, ephemeral=True)

    # TODO Add commands/support for
    #    Look at arbirtary range of dates
    #    Look at stats per hero/map/mode
    #    Look at stats per season

    @app_commands.command(name='add-stadium-game', description='Record stadium game.')
    @app_commands.describe(
        result='Whether you won or lost the game.',
        hero='The hero played in this game.',
        round_1_power='The power selected in Round #1.',
        round_3_power='The power selected in Round #3.',
        round_5_power='The power selected in Round #5. Leave blank, if the game didn\'t reach Round #5.',
        round_7_power='The power selected in Round #7. Leave blank, if the game didn\'t reach Round #7.',
        date='Optional way to record games that happened at a previous date. Use MM/DD(/YYYY)? format. If not set, game is recorded as today.')
    @app_commands.autocomplete(
        hero=stadium_hero_autocomplete,
        # TODO Incorporate power usage rate into sorting of autocomplete
        round_1_power=power_autocomplete,
        round_3_power=power_autocomplete,
        round_5_power=power_autocomplete,
        round_7_power=power_autocomplete)
    @app_commands.choices(result=[
        app_commands.Choice(name='Win', value='Win'),
        app_commands.Choice(name='Loss', value='Loss'),
    ])
    async def add_stadium_game(
            self,
            interaction: discord.Interaction,
            # TODO Move result to the last parameter
            result: str,
            hero: str,
            round_1_power: str,
            round_3_power: str,
            # Make these required, but allow for a N/A option
            round_5_power: typing.Optional[str] = None,
            round_7_power: typing.Optional[str] = None,
            date: typing.Optional[str] = None):

        season = self.ow_tracker_manager.getSeason(interaction.user.id)

        # Get current time in PT or use the supplied date parameter.
        dt = TU.now()
        if date is not None:
            _, dt, err = parseDate(date, base_dt=dt)
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return

        stadium_game = StadiumGame(
            result, hero, season,
            round_1_power, round_3_power, round_5_power, round_7_power,
            dt)

        latest_game = self.ow_tracker_manager.addStadiumGame(interaction.user.id, stadium_game)
        message = 'Game added.\n' + self._getRecentStadiumResultMessage(interaction.user.id, num_days=7)
        message += '\nAdded Game:\n' + latest_game.msgStr()

        await interaction.response.send_message(message, ephemeral=True)

    def _getRecentStadiumResultMessage(self, user_id, num_days=7):
        session_games = self.ow_tracker_manager.getStadiumGamesFromPastDays(
            user_id, num_days=1)
        total_games = self.ow_tracker_manager.getStadiumGamesFromPastDays(
            user_id, num_days=num_days)

        #  Today's Results | Recent Results (k days)
        # ----------------------------------------------
        #  Total -> XX-XX  | Total -> XX-XX
        #  Tank  -> X-X    | Tank  -> X-X
        #  DPS   -> X-X    | DPS   -> X-X
        #  Supp  -> X-X    | Supp  -> X-X
        #
        # %%GOAL_TABLE%%%
        # Weekly Streak: XX week active streak

        session_header = 'Today\'s Results'
        session_lines = self._getStadiumSummaryMessageByLine(session_games)

        total_header = 'Recent Results ({} days)'.format(num_days)
        total_lines = self._getStadiumSummaryMessageByLine(total_games)

        session_width = max(map(len, [session_header] + session_lines))

        joiner = ' | '

        header = ' ' + session_header + ' ' * (
            session_width - len(session_header)) + joiner + total_header
        lines = [
            ' ' + sl + ' ' * (session_width - len(sl)) + joiner + tl
            for sl, tl in zip(session_lines, total_lines)
        ]

        msg = '\n'.join(['```', header, '-' * (len(header) + 1)] + lines + ['```'])

        weekly_tracker = self.ow_tracker_manager.getWeeklyTracker(user_id)
        if weekly_tracker is not None:
            current_week = weekly_tracker.getCurrentWeek()
            msg += '\n\n```\n' + current_week.getGoalTable() + '\n'

            active_streak = weekly_tracker.getActiveStreak()
            if active_streak <= 0:
                msg += '\nWeekly Streak: No active streak```'
            elif active_streak == 1:
                msg += '\nWeekly Streak: 1 week active streak```'
            else:
                msg += '\nWeekly Streak: ' + str(active_streak) + ' weeks active streak```'
        else:
            msg += '\n\n```Weekly Goal NOT SET!!!```'

        return msg

    def _getStadiumSummaryMessageByLine(self, games):
        overall_result = {result: 0 for result in StadiumGame.RESULTS}
        result_by_role = {(role, result): 0
                          for role in ROLES
                          for result in StadiumGame.RESULTS}
        for game in games:
            overall_result[game.result] += 1
            if (game.role, game.result) in result_by_role:
                result_by_role[(game.role, game.result)] += 1

        return [
            'Total -> {}-{}'.format(overall_result[StadiumGame.WIN],
                                       overall_result[StadiumGame.LOSS]),
            'Tank  -> {}-{}'.format(
                result_by_role[(TANK, StadiumGame.WIN)],
                result_by_role[(TANK, StadiumGame.LOSS)]),
            'DPS   -> {}-{}'.format(
                result_by_role[(DPS, StadiumGame.WIN)],
                result_by_role[(DPS, StadiumGame.LOSS)]),
            'Supp  -> {}-{}'.format(
                result_by_role[(SUPPORT, StadiumGame.WIN)],
                result_by_role[(SUPPORT, StadiumGame.LOSS)])
        ]


class OverwatchTrackerManager: 

    def __init__(self, ow_tracker_fname=OW_TRACKER_FILENAME, event_calendar=None, discord_client=None):
        self.discord_client = discord_client
        self.ow_tracker_fname = ow_tracker_fname
        self.loadTrackersFromFile()

        self.event_calendar = event_calendar

        if self.event_calendar is not None:
            print(f'Adding event for {self.getNextWeeklyGoalEventTime().isoformat()}')
            self.event_calendar.addEvent(EC.Event(self.getNextWeeklyGoalEventTime(), self.upateWeeklyChallenge))

    def getDiscordCommands(self):
        return [OwTrackerDiscordCommands(self)]

    # TODO make this async
    def loadTrackersFromFile(self):
        # If file does not exist, then init self.overwatch_trackers to empty dict
        if not os.path.exists(self.ow_tracker_fname):
            self.overwatch_trackers = {}
            self.saveTrackersToFile()
            return

        with open(self.ow_tracker_fname, 'rb') as f:
            self.overwatch_trackers = pickle.load(f)

        # Migrate and sanitize trackers
        for _, owt in self.overwatch_trackers.items():
            if not hasattr(owt, 'comp_mode') or owt.comp_mode not in COMP_MODES:
                owt.comp_mode = None

            for game in getattr(owt, 'games', None) or []:
                if isinstance(game, OverwatchGame) and not hasattr(game, 'mode'):
                    game.mode = DEFAULT_COMP_MODE

            selected_game = getattr(owt, 'selected_game', None)
            if isinstance(selected_game, OverwatchGame) and not hasattr(selected_game, 'mode'):
                selected_game.mode = DEFAULT_COMP_MODE

            if not hasattr(owt, 'weekly_tracker') or owt.weekly_tracker is None:
                continue
            wt = owt.weekly_tracker
            if not hasattr(wt, 'current_week') or wt.current_week is None:
                wt.current_week = SingleWeek(None, TU.now())
            if not hasattr(wt, 'previous_weeks') or wt.previous_weeks is None:
                wt.previous_weeks = []
            for week in [wt.current_week] + wt.previous_weeks:
                if week is None:
                    continue
                # Handle case where week goal might be uninitialized
                if week.goal is None:
                    week.goal = Goal(None)
                elif isinstance(week.goal, int):
                    week.goal = Goal(week.goal)
                if not hasattr(week, 'skipped'):
                    week.skipped = False
                for game in getattr(week, 'games', None) or []:
                    if isinstance(game, OverwatchGame) and not hasattr(game, 'mode'):
                        game.mode = DEFAULT_COMP_MODE

    # TODO make this async
    # TODO Add a lock for this
    def saveTrackersToFile(self):
        with open(self.ow_tracker_fname, 'wb') as f:
            pickle.dump(self.overwatch_trackers, f)

    def addGame(self, user_id, overwatch_game):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        rv = overwatch_tracker.addGame(overwatch_game)
        self.saveTrackersToFile()
        return rv

    def addHeroToSelectedGame(self, user_id, hero, weight):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        result = overwatch_tracker.addHeroToSelectedGame(hero, weight)
        if result is not None:
            self.saveTrackersToFile()
        return result

    def getGamesFromPastDays(self, user_id, num_days=7):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.getGamesFromPastDays(num_days=num_days)

    def getRecentGames(self, user_id, num_games=10, mode=None):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.getRecentGames(num_games=num_games, mode=mode)

    def getRecentGamesWithIndices(self, user_id, num_games=10, mode=None):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.getRecentGamesWithIndices(
            num_games=num_games, mode=mode)

    def selectGame(self, user_id, game_ind):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.selectGame(game_ind)

    def updateGame(self, user_id, result, map, hero, weight, season, mode=None):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        updated_game = overwatch_tracker.updateGame(result, map, hero, weight,
                                                    season, mode=mode)
        if updated_game is not None:
            self.saveTrackersToFile()
        return updated_game

    def _getOrCreateOwTrackerForUser(self, user_id):
        if user_id not in self.overwatch_trackers:
            self.overwatch_trackers[user_id] = OverwatchTracker()
        return self.overwatch_trackers[user_id]

    def getSeason(self, user_id):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.season

    def updateSeason(self, user_id, new_season):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        season_changed = overwatch_tracker.updateSeason(new_season)
        if season_changed:
            self.saveTrackersToFile()

    def getCompMode(self, user_id):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.getCompMode()

    def updateCompMode(self, user_id, new_mode):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        mode_changed = overwatch_tracker.updateCompMode(new_mode)
        if mode_changed:
            self.saveTrackersToFile()

    def getHeroUsage(self, user_id, mode=None):
        return self._getOrCreateOwTrackerForUser(user_id).getHeroUsage(mode=mode)

    def getHeroUsageByResult(self, user_id, mode=None):
        return self._getOrCreateOwTrackerForUser(
            user_id).getHeroUsageByResult(mode=mode)

    def getSelectedRole(self, user_id):
        if user_id not in self.overwatch_trackers:
            return None
        return self._getOrCreateOwTrackerForUser(user_id).getSelectedRole()

    def getSelectedRoleForAutocomplete(self, user_id):
        if user_id not in self.overwatch_trackers:
            return None
        return self._getOrCreateOwTrackerForUser(
            user_id).getSelectedRoleForAutocomplete()

    def getWeeklyTracker(self, user_id):
        if user_id not in self.overwatch_trackers:
            return None
        return self._getOrCreateOwTrackerForUser(user_id).getWeeklyTracker()

    def getWeeklyGoal(self, user_id, target_date=None):
        if user_id not in self.overwatch_trackers:
            return None
        return self._getOrCreateOwTrackerForUser(user_id).getWeeklyGoal(target_date=target_date)
    
    def setWeeklyGoal(self, user_id, new_weekly_goal=None, skip=None, target_date=None):
        tracker = self._getOrCreateOwTrackerForUser(user_id)
        res = tracker.setWeeklyGoal(new_weekly_goal=new_weekly_goal, skip=skip, target_date=target_date)
        self.saveTrackersToFile()
        return res

    def getCurrentWeeklyGoalStatus(self, user_id):
        return self._getOrCreateOwTrackerForUser(user_id).getCurrentWeeklyGoal()

    async def upateWeeklyChallenge(self):
        for user_id, tracker in self.overwatch_trackers.items():
            # Reset daily carry-over comp mode so the user sets it at least once each new day.
            if hasattr(tracker, 'clearCompMode'):
                tracker.clearCompMode()

            weekly_tracker = tracker.getWeeklyTracker() 
            if weekly_tracker is None:
                continue

            # Check the status of the weekly Goal
            current_week = weekly_tracker.getCurrentWeek()
            if current_week is None:
                continue

            # Check the Active Streak and Longest Streak
            active_streak = weekly_tracker.getActiveStreak()
            longest_streak = weekly_tracker.getLongestStreak()
            
            # Message template
            # 
            #                 Weekly Goal Summary                 
            # ----------------------------------------------------
            # |       | Total | Comp | Stad | Tank |  DPS | Supp |
            # ----------------------------------------------------
            # | Games |    ## |   ## |   ## |   ## |   ## |   ## |
            # | Goal  |    ## |   ## |   ## |   ## |   ## |   ## |
            # ----------------------------------------------------
            # | Current Streak | ## |
            # | Longest Streak | ## |
            # -----------------------
            #
            # There are XX days left in the week / This week is now over, good luck next week!
            # TODO Add more stats --> Record this week, # of comp and staidum games, weird map and hero stats (most frequent map, most chosen hero, highest wr hero this week, ...)
            # TODO More stats on the streaks (avg number of games, highest number of games in one week, ...)

            # TODO Add a gif or emote based on what happened (met goal --> airhorns, etc.; didn't meet goal --> sad face, etc.)
            # TODO Add a try except block around the message sending so that it doesn't mess with the state being upodated
            if getattr(current_week, 'skipped', False):
                total_val = comp_val = stadium_val = tank_val = dps_val = support_val = 'SKIP'
            elif current_week.goal is None:
                total_val = comp_val = stadium_val = tank_val = dps_val = support_val = None
            else:
                total_val = current_week.goal.total
                comp_val = current_week.goal.comp
                stadium_val = current_week.goal.stadium
                tank_val = current_week.goal.tank
                dps_val = current_week.goal.dps
                support_val = current_week.goal.support

            t1 = f'-------------------------------\n' + \
                 f'|       | Total | Comp | Stad |\n' + \
                 f'-------------------------------\n' + \
                 f'| Games |  {formatNum(len(current_week.games), digits=4)} | {formatNum(len(current_week.getCompGames()), digits=4)} | {formatNum(len(current_week.getStadiumGames()), digits=4)} |\n' + \
                 f'| Goal  |  {formatNum(total_val, digits=4)} | {formatNum(comp_val, digits=4)} | {formatNum(stadium_val, digits=4)} |\n' + \
                 f'-------------------------------'

            t2 = f'|       |  Tank |  DPS | Supp |\n' + \
                 f'-------------------------------\n' + \
                 f'| Games |  {formatNum(len(current_week.getTankGames()), digits=4)} | {formatNum(len(current_week.getDpsGames()), digits=4)} | {formatNum(len(current_week.getSupportGames()), digits=4)} |\n' + \
                 f'| Goal  |  {formatNum(tank_val, digits=4)} | {formatNum(dps_val, digits=4)} | {formatNum(support_val, digits=4)} |\n' + \
                 f'-------------------------------'

            streaks = f'| Current Streak | {formatNum(active_streak, digits=2)} |\n' + \
                      f'| Longest Streak | {formatNum(longest_streak, digits=2)} |\n' + \
                      f'-----------------------'

            msg = '```\n' + \
                  f'                Weekly Goal Summary                 \n' + \
                  t1 + '\n' + \
                  t2 + '\n' + \
                  streaks + '\n' + \
                  '```'

            if getattr(current_week, 'skipped', False):
                status_statement = "This week's goal is SKIPPED."
            elif current_week.isGoalMet():
                status_statement = "This week's goal has been MET! 🎉"
            else:
                status_statement = "This week's goal has NOT been met yet."

            msg += f'\nStatus: {status_statement}'

            # Advance to to the next week if it is tuesday
            now = TU.now()
            if now.weekday() == 1:
                msg += '\n\nThe week is now over, good luck for the next week!'
                try:
                    tracker.advanceWeek()
                except Exception as e:
                    print(f'Got exception when trying to send message:\n{str(e)}')
                    msg += f'\n\nGot the following exception when trying to advance week: {str(e)}'
            else:
                days_left = 1 - now.weekday()
                if days_left <= 0:
                    days_left += 7
                msg += f'\n\nThere {"are" if days_left != 1 else "is"} {days_left} day{"s" if days_left != 1 else ""} left in this week.'

            print(f'Trying to send the following msg:\n"{msg}"')

            # Send message directly to the user
            try:
                user = await self.discord_client.fetch_user(user_id)
                await user.send(msg)
            except Exception as e:
                print(f'Got exception when trying to send message:\n{str(e)}')

        self.saveTrackersToFile()
        return EC.Event(self.getNextWeeklyGoalEventTime(), self.upateWeeklyChallenge)

    def getNextWeeklyGoalEventTime(self, everyday = True):
        now = TU.now()

        if everyday:
            # Run the event on the next day.
            et = TU.next_daily_time(hour=8, reference_dt=now, include_today=False)
        else:
            # If everyday is False, then post on the next Tuesday (with a 15-minute cutoff buffer at 7:45 AM).
            et = TU.next_weekday_time(weekday=1, hour=8, reference_dt=now, buffer_minutes=15)

        logging.info('getNextWeeklyGoalEventTime(): now = %s, et = %s', now.isoformat(), et.isoformat())
        return et
    
    def recomputeWeeklyGoals(self, user_id):
        if user_id not in self.overwatch_trackers:
            return None
        return self._getOrCreateOwTrackerForUser(user_id).recomputeWeeklyGoals()

    # Stadium
    def addStadiumGame(self, user_id, stadium_game):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        rv = overwatch_tracker.addStadiumGame(stadium_game)
        self.saveTrackersToFile()
        return rv

    def getStadiumGamesFromPastDays(self, user_id, num_days=7):
        overwatch_tracker = self._getOrCreateOwTrackerForUser(user_id)
        return overwatch_tracker.getStadiumGamesFromPastDays(num_days=num_days)


# Tracks OW games for a single person
class OverwatchTracker:

    def __init__(self):
        # List of OverwatchGames (regular comp)
        self.games = []
        self.selected_game = None
        
        # Hero usage is just for regular comp
        self.hero_usage = None
        self.hero_usage_by_result = None

        # List of StadiumGames (stadium)
        self.stadium_games = []
        self.selected_stadium_game = None

        # Season is shared between Regular comp + Stadium
        self.season = -1

        # Carry-over comp mode for new games (cleared daily, None until set)
        self.comp_mode = None

        # Tracker for weekly goal of number of games.
        self.weekly_tracker = WeeklyTracker()

    # Regular Comp
    def addGame(self, overwatch_game):
        self.games.append(overwatch_game)
        self.selected_game = self.games[-1]
        self.comp_mode = overwatch_game.getMode()
        if getattr(self, 'hero_usage', None) is None or getattr(
                self, 'hero_usage_by_result', None) is None:
            self._calculateHeroUsage()
        else:
            self._addGameToHeroUsage(self.selected_game)
        if hasattr(self, 'weekly_tracker') and self.weekly_tracker is not None:
            self.weekly_tracker.addGame(overwatch_game)
        return self.selected_game

    def addHeroToSelectedGame(self, hero, weight):
        if self.selected_game is None:
            return None
        self.selected_game.heroes.append((getHero(hero), weight))
        self.selected_game.updateRole()
        self._calculateHeroUsage()
        return self.selected_game

    def getGamesFromPastDays(self, num_days=7):
        return self._getRecentGames(self.games, num_days)

    def getRecentGames(self, num_games=10, mode=None):
        games = self.games if mode is None else [
            g for g in self.games if g.getMode() == mode
        ]
        if len(games) == 0:
            return []

        if len(games) < num_games:
            num_games = len(games)

        return games[-num_games:]

    def getRecentGamesWithIndices(self, num_games=10, mode=None):
        total = len(self.games)
        indexed = [
            (total - idx, g) for idx, g in enumerate(self.games)
            if mode is None or g.getMode() == mode
        ]
        if len(indexed) == 0:
            return []

        if len(indexed) < num_games:
            num_games = len(indexed)

        return indexed[-num_games:]

    def selectGame(self, game_ind):
        if game_ind < 1 or len(self.games) < game_ind:
            return None

        self.selected_game = self.games[-game_ind]
        return self.selected_game

    def updateGame(self, result, map, hero, weight, season, mode=None):
        if self.selected_game is None:
            return None

        usage_affected = (result is not None or hero is not None
                          or season is not None)

        if result is not None:
            self.selected_game.result = result

        if map is not None:
            self.selected_game.map = getMap(map)

        if mode is not None and mode in COMP_MODES:
            self.selected_game.mode = mode
            if self.games and self.selected_game is self.games[-1]:
                self.comp_mode = mode

        if hero is not None:
            hero = getHero(hero)
            self.selected_game.heroes = [(hero, weight)]

        if hero is not None or mode is not None:
            self.selected_game.updateRole()

        if season is not None:
            self.selected_game.season = season

        if usage_affected:
            self._calculateHeroUsage()

        return self.selected_game

    def getSelectedRole(self):
        if self.selected_game is None:
            return None
        return self.selected_game.role

    def getSelectedRoleForAutocomplete(self):
        if self.selected_game is None:
            return None
        if self.selected_game.isOpenQueue():
            return None
        return self.selected_game.role

    # Comp Mode
    def getCompMode(self):
        mode = getattr(self, 'comp_mode', None)
        return mode if mode in COMP_MODES else None

    def updateCompMode(self, new_mode):
        if new_mode is None:
            mode_changed = (self.getCompMode() is not None)
            self.comp_mode = None
            return mode_changed
        if new_mode not in COMP_MODES:
            return False
        mode_changed = (self.getCompMode() != new_mode)
        self.comp_mode = new_mode
        return mode_changed

    def clearCompMode(self):
        self.comp_mode = None

    # Season
    def updateSeason(self, new_season):
        season_changed = (self.season != new_season)
        self.season = new_season

        # When the season is changed, redo hero usage statistics, since we only care about last three seasons.
        if season_changed:
            self._calculateHeroUsage()
        return season_changed

    # Hero Usage
    # TODO Add a function to check that hero_usage is consistent (Sum should be total games in last k seasons, no values should be negative)
    def getHeroUsage(self, mode=None):
        if mode is not None:
            hero_usage, _ = self._computeHeroUsage(mode=mode)
            return hero_usage
        if getattr(self, 'hero_usage', None) is None:
            self._calculateHeroUsage()
        return self.hero_usage

    def getHeroUsageByResult(self, mode=None):
        if mode is not None:
            _, hero_usage_by_result = self._computeHeroUsage(mode=mode)
            return hero_usage_by_result
        if getattr(self, 'hero_usage_by_result', None) is None:
            self._calculateHeroUsage()
        return self.hero_usage_by_result

    def _computeHeroUsage(self, mode=None):
        hero_usage = {}
        hero_usage_by_result = {}

        if not self.games:
            return hero_usage, hero_usage_by_result

        # Assumes that seasons are in an ascending order (seasons with larger numbers occur after seasons with lower numbers)
        all_seasons = sorted(
            list(set([getattr(game, 'season', 5) for game in self.games] + [self.season])),
            reverse=True)
        lookback_seasons = 3
        # All games from include_season and onwards will be calculated.
        include_season = all_seasons[lookback_seasons - 1] if len(
            all_seasons) >= lookback_seasons else all_seasons[-1]

        for game in self.games:
            if not hasattr(game, 'season'):
                game.season = 5

            if mode is not None and game.getMode() != mode:
                continue

            # Only consider games from the current season and previous 2 seasons.
            if game.season < include_season:
                continue

            total_weight = sum(w for _, w in game.heroes)
            if total_weight <= 0:
                continue
            for h, w in game.heroes:
                if h not in hero_usage:
                    hero_usage[h] = 0.0
                    hero_usage_by_result[h] = {
                        v: 0.0
                        for v in OverwatchGame.RESULTS
                    }
                hero_usage[h] += w / total_weight
                hero_usage_by_result[h][game.result] += w / total_weight

        return hero_usage, hero_usage_by_result

    def _calculateHeroUsage(self):
        self.hero_usage, self.hero_usage_by_result = self._computeHeroUsage(
            mode=None)

    def _removeGameFromHeroUsage(self, game):
        if getattr(self, 'hero_usage', None) is None or getattr(
                self, 'hero_usage_by_result', None) is None:
            return
        total_weight = sum(w for _, w in game.heroes)
        if total_weight <= 0:
            return
        for h, w in game.heroes:
            if h in self.hero_usage:
                self.hero_usage[h] -= w / total_weight
                self.hero_usage_by_result[h][game.result] -= w / total_weight

                if self.hero_usage[h] <= 1e-9:
                    del self.hero_usage[h]
                    del self.hero_usage_by_result[h]

    def _addGameToHeroUsage(self, game):
        if getattr(self, 'hero_usage', None) is None or getattr(
                self, 'hero_usage_by_result', None) is None:
            self.hero_usage = {}
            self.hero_usage_by_result = {}
        total_weight = sum(w for _, w in game.heroes)
        if total_weight <= 0:
            return
        for h, w in game.heroes:
            if h not in self.hero_usage:
                self.hero_usage[h] = 0.0
                self.hero_usage_by_result[h] = {
                    v: 0.0
                    for v in OverwatchGame.RESULTS
                }

            self.hero_usage[h] += w / total_weight
            self.hero_usage_by_result[h][game.result] += w / total_weight

    # Weekly Goal
    def getWeeklyTracker(self):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            return None
        return self.weekly_tracker

    def getWeeklyGoal(self, target_date=None):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            return None
        return self.weekly_tracker.getGoal(target_date=target_date)

    def setWeeklyGoal(self, new_weekly_goal=None, skip=None, target_date=None):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            self.weekly_tracker = WeeklyTracker()

        if target_date is not None:
            target_week = self.weekly_tracker.getWeekForDate(target_date)
            if target_week is None:
                return False
        else:
            target_week = self.weekly_tracker.getCurrentWeek()

        if new_weekly_goal is not None:
            if isinstance(new_weekly_goal, int):
                new_weekly_goal = Goal(new_weekly_goal)
            target_week.goal = new_weekly_goal
        if skip is not None:
            target_week.skipped = skip
        return True

    def getCurrentWeeklyGoal(self):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            return None
        return self.weekly_tracker.getCurrentWeek()

    def advanceWeek(self):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            return
        self.weekly_tracker.advanceWeek()

    def recomputeWeeklyGoals(self):
        if not hasattr(self, 'weekly_tracker') or self.weekly_tracker is None:
            return
        self.weekly_tracker.recomputeWeeklyGoals()

    # Stadium
    def _initStadium(self):
        if not hasattr(self, 'stadium_games'):
            self.stadium_games = []
            self.selected_stadium_game = None

    def addStadiumGame(self, stadium_game):
        self._initStadium()
        self.stadium_games.append(stadium_game)
        self.selected_stadium_game = self.stadium_games[-1]
        if hasattr(self, 'weekly_tracker'):
            self.weekly_tracker.addGame(stadium_game)
        return self.selected_stadium_game

    def getStadiumGamesFromPastDays(self, num_days=7):
        self._initStadium()
        return self._getRecentGames(self.stadium_games, num_days)

    def getRecentStadiumGames(self, num_games=10):
        self._initStadium()
        if len(self.stadium_games) == 0:
            return []

        if len(self.stadium_games) < num_games:
            num_games = len(self.stadium_games)

        return self.stadium_games[-num_games:]

    def selectStadiumGame(self, game_ind):
        self._initStadium()
        if len(self.stadium_games) < game_ind:
            return None

        self.selected_stadium_game = self.stadium_games[-game_ind]
        return self.selected_stadium_game

    def updateStadiumGame(self, result, hero, season, power1, power2, power3, power4):
        if result is not None:
            self.selected_stadium_game.result = result

        if hero is not None:
            self.selected_stadium_game.hero = getHero(hero)

        if season is not None:
            self.selected_stadium_game.season = season

        if power1 is not None and power2 is not None:
            self.selected_stadium_game.power1 = power1
            self.selected_stadium_game.power2 = power2
            self.selected_stadium_game.power3 = power3
            self.selected_stadium_game.power4 = power4

    # Helper functions with code shared between regular comp and stadium
    def _getRecentGames(self, games, num_days):
        # TMP check that games are in sorted order by date.
        prev_date = None
        for game in games:
            if prev_date is not None and game.datetime < prev_date:
                logging.info('Games are not in sorted order by date.')
            prev_date = game.datetime

        rv = []
        now_pt = TU.now()
        todays_cutoff = TU.combine_in_tz(now_pt.date(), time(hour=6, minute=0))
        days_back = num_days - (1 if now_pt >= todays_cutoff else 0)
        cutoff_day = TU.combine_in_tz(now_pt.date() - timedelta(days=days_back), time(hour=6, minute=0))

        logging.info('todays_cutoff: %s, cutoff_day: %s', str(todays_cutoff),
                     str(cutoff_day))
        for game in reversed(games):
            logging.info('game.datetime: %s', str(game.datetime))
            if game.datetime <= cutoff_day:
                break
            rv.append(game)
        return reversed(rv)

class OverwatchGame:
    WIN = 'Win'
    LOSS = 'Loss'
    DRAW = 'Draw'
    RESULTS = [WIN, LOSS, DRAW]

    def __init__(self, result, map, hero, weight, season, mode=DEFAULT_COMP_MODE):
        self.result = result

        self.map = getMap(map)

        hero = getHero(hero)
        self.mode = mode if mode in COMP_MODES else DEFAULT_COMP_MODE

        self.season = season

        # List of two-ples of (hero, weight)
        self.heroes = [(hero, weight)]
        self.role = self.computeRole()

        # Date is now deprecated!
        self.datetime = TU.now()
        self.date = self.datetime.date()
        logging.info('Created game with datetime: %s', str(self.datetime))

    def getMode(self):
        mode = getattr(self, 'mode', DEFAULT_COMP_MODE)
        return mode if mode in COMP_MODES else DEFAULT_COMP_MODE

    def isOpenQueue(self):
        return self.getMode() in OPEN_QUEUE_MODES

    def isRoleQueue(self):
        return self.getMode() in ROLE_QUEUE_MODES

    def computeRole(self):
        if not getattr(self, 'heroes', None):
            return getattr(self, 'role', None)

        if self.isOpenQueue():
            role_weights = {role: 0.0 for role in ROLES}
            for hero, weight in self.heroes:
                hero_role = HEROES.get(hero)
                if hero_role in role_weights:
                    role_weights[hero_role] += weight

            # ROLES is [TANK, DPS, SUPPORT], so iterating in ROLES order and
            # using strict > breaks ties in order: Tank, DPS, Support.
            best_role = None
            best_weight = 0.0
            for role in ROLES:
                w = round(role_weights[role], 9)
                if w > best_weight:
                    best_weight = w
                    best_role = role
            if best_role is not None:
                return best_role

        first_hero = self.heroes[0][0]
        if first_hero in HEROES:
            return HEROES[first_hero]
        return 'Invalid hero: ' + first_hero

    def updateRole(self):
        self.role = self.computeRole()
        return self.role

    def heroList(self):
        if len(self.heroes) == 0:
            return ''
        if len(self.heroes) == 1:
            return self.heroes[0][0]

        total_weight = sum(weight for _, weight in self.heroes)
        return ', '.join(
            map(
                lambda x: '{}({}%)'.format(x[0],
                                           round(x[1] / total_weight * 100)),
                self.heroes))

    def msgStr(self):
        # TODO format this message better
        return '```\nMode   --> {}\nMap    --> {}\nRole   --> {}\nResult --> {}\nHeroes --> {}\n```'.format(
            self.getMode(), self.map, self.role, self.result, self.heroList())


class StadiumGame:
    WIN = 'Win'
    LOSS = 'Loss'
    RESULTS = [WIN, LOSS]

    def __init__(self, result, hero, season, power1, power2, power3, power4, dt):
        self.result = result
        self.hero = getHero(hero)
        self.role = HEROES[self.hero]
        self.season = season
        self.datetime = dt

        self.power1 = power1  # Round 1 power
        self.power2 = power2  # Round 3 power
        self.power3 = power3  # Round 5 power (if None, then game ended before round 5)
        self.power4 = power4  # Round 7 power (if None, then game ended before round 7)

    def msgStr(self):
        power_str = f'{self.power1}, {self.power2}'
        if self.power3 is not None:
            power_str += f', {self.power3}'
            if self.power4 is not None:
                power_str += f', {self.power4}'

        dt_str = self.datetime.strftime('%b %-d %Y, %I:%M %p')

        return f'```\nResult --> {self.result}\nHero --> {self.hero}\nPowers: {power_str}\nSeason: {self.season}\nDateTime: {dt_str}\n```'


class WeeklyTracker:
    def __init__(self, goal = None):
        self.current_week = SingleWeek(goal, TU.now())
        self.previous_weeks = []

    def getWeekForDate(self, target_date):
        if isinstance(target_date, str):
            target_d, _, err = parseDate(target_date)
            if err:
                return None
        elif isinstance(target_date, datetime):
            target_d = get_pacific_date(target_date)
        elif isinstance(target_date, date_cls):
            target_d = target_date
        else:
            return None

        all_weeks = [w for w in self.getPreviousWeeks() + [self.getCurrentWeek()] if w is not None and getattr(w, 'start', None) is not None]
        if not all_weeks:
            return None

        all_weeks.sort(key=lambda w: w.start)

        matching_weeks = []
        for w in all_weeks:
            start_date = get_pacific_date(w.start)
            if w.end is not None:
                end_date = get_pacific_date(w.end)
            else:
                start_dt = TU.to_tz(w.start)
                for pd in range(1, 8):
                    candidate = start_dt + timedelta(days=pd)
                    if candidate.weekday() == 1:
                        end_date = candidate.date()
                        break
                else:
                    end_date = (start_dt + timedelta(days=7)).date()

            # If target_d is at or after start_date and strictly before end_date, it's inside this week.
            # If target_d == end_date, it is the change date and belongs to the week starting, NOT ending.
            if (start_date <= target_d < end_date) or (start_date == target_d and start_date == end_date):
                matching_weeks.append((w, start_date == target_d))

        if not matching_weeks:
            return None

        starting_weeks = [w for w, is_start in matching_weeks if is_start]
        if starting_weeks:
            return starting_weeks[-1]

        return matching_weeks[-1][0]

    def getGoal(self, target_date=None):
        if target_date is not None:
            week = self.getWeekForDate(target_date)
            return week.goal if week is not None else None
        current_week = self.getCurrentWeek()
        return current_week.goal if current_week is not None else None

    def setGoal(self, new_goal, target_date=None):
        if isinstance(new_goal, int):
            new_goal = Goal(new_goal)
        if target_date is not None:
            week = self.getWeekForDate(target_date)
            if week is None:
                return False
            week.goal = new_goal
            return True
        self.getCurrentWeek().goal = new_goal
        return True

    def addGame(self, game):
        self.getCurrentWeek().games.append(game)

    def getCurrentWeek(self):
        if not hasattr(self, 'current_week') or self.current_week is None:
            self.current_week = SingleWeek(None, TU.now())
        return self.current_week

    def getPreviousWeeks(self):
        if not hasattr(self, 'previous_weeks') or self.previous_weeks is None:
            self.previous_weeks = []
        return self.previous_weeks

    def getActiveStreak(self):
        # Go through previous_weeks in reverse order (Should be reverse chronological order)
        pw_streak = 0
        for pw in reversed(self.getPreviousWeeks()):
            if pw is None or getattr(pw, 'skipped', False):
                continue
            if not pw.isGoalMet():
                break
            pw_streak += 1

        # If we have met the streak in the current week, then add it to the streak.
        cw = self.getCurrentWeek()
        if cw is not None and cw.isGoalMet() and not getattr(cw, 'skipped', False):
            return pw_streak + 1
        # If we haven't me the streak in the current week, then it won't break the streak, but it doesn't count.
        return pw_streak

    def getLongestStreak(self):
        longest_streak = 0
        current_streak = 0
        weeks = [w for w in self.getPreviousWeeks() + [self.getCurrentWeek()] if w is not None]
        for w in weeks:
            if getattr(w, 'skipped', False):
                continue
            if w.isGoalMet():
                current_streak += 1
                if longest_streak is None or longest_streak < current_streak:
                    longest_streak = current_streak
            else:
                current_streak = 0
        return longest_streak

    def advanceWeek(self):
        # Log current state before advancing week
        logging.info('Starting advanceWeek')
        t = TU.now()

        if not hasattr(self, 'previous_weeks') or self.previous_weeks is None:
            self.previous_weeks = []

        if hasattr(self, 'current_week') and self.current_week is not None:
            self.logState("pre-advanceWeek")
            last_week = self.current_week
            last_week.end = t
            self.previous_weeks.append(last_week)

            if last_week.goal is None:
                next_goal = Goal(None)
            elif hasattr(last_week.goal, 'copy'):
                next_goal = last_week.goal.copy()
            elif isinstance(last_week.goal, int):
                next_goal = Goal(last_week.goal)
            else:
                next_goal = Goal(None)
        else:
            next_goal = Goal(None)

        self.current_week = SingleWeek(next_goal, t, end = None, games = [], skipped = False)

        # Check that self.previous_weeks is sorted from oldest to newest
        for i in range(len(self.previous_weeks) - 1):
            first_week = self.previous_weeks[i]
            second_week = self.previous_weeks[i+1]

            if first_week is not None and second_week is not None and first_week.start >= second_week.start:
                print('WARNING WEEKLY STATUS VALUES ARE NOT IN THE EXPECTED ORDER!!!!!!')

        # Log current state before advancing week
        self.logState("post-advanceWeek")
        logging.info('Ending advanceWeek')
    
    def logState(self, prefix):
        # TODO Log details about the games.
        cw = getattr(self, 'current_week', None)
        if cw is None:
            logging.info(f"{prefix} - self.current_week = None")
        else:
            end_str = 'None' if cw.end is None else cw.end.isoformat()
            logging.info(f"{prefix} - self.current_week = [goal: {cw.goal}, start: {cw.start.isoformat()}, end: {end_str}, len(games): {len(cw.games)}]")

        pw_list = getattr(self, 'previous_weeks', []) or []
        for i, pw in enumerate(pw_list):
            if pw is None:
                continue
            end_str = 'None' if pw.end is None else pw.end.isoformat()
            logging.info(f"{prefix} - self.previous_weeks[{i}] = [goal: {pw.goal}, start: {pw.start.isoformat()}, end: {end_str}, len(games): {len(pw.games)}]")

    def recomputeWeeklyGoals(self, all_games = None):
        # TODO Remove debuging printing. This function shouldn't be used often, so I think its fairly okay to leave it.

        # Start the new state
        all_weeks = [w for w in self.getPreviousWeeks() + [self.getCurrentWeek()] if w is not None]
        if not all_weeks:
            return

        new_previous_weeks = []
        new_current_week = None

        # Start at the earliest week.
        start_datetime = min(w.start for w in all_weeks if getattr(w, 'start', None) is not None)

        if all_games is None:
            # If all_games is None, then use existing games in the weekly tracker.
            all_games = [g for w in all_weeks for g in w.games]
        else:
            # Otherwise filter out games form before the initial start_datetime.
            all_games = [g for g in all_games if start_datetime <= g.datetime]
        while True:
            # Calculate the next end time. Try adding some number of days (start at one, go up to 7) until end_datetime is a Tuesday
            start_date_pt = TU.to_tz(start_datetime).date()
            for pd in range(1, 8):
                end_datetime = TU.combine_in_tz(start_date_pt + timedelta(days=pd), time(hour=8))
                if end_datetime.weekday() == 1:
                    break
            print(f'Constructing a week from {start_datetime.isoformat()} to {end_datetime.isoformat()}')

            # Find the set of games in that week, and put them into a group
            this_games = [g for g in all_games if start_datetime <= g.datetime and g.datetime < end_datetime]
            for g in this_games:
                gt = 'Stadium' if isinstance(g, StadiumGame) else 'Comp'
                print(f'Adding game to this week: datetime={g.datetime.isoformat()}, type={gt}, result={g.result}')

            # Figure out the goal for that week.
            # Look for an exact/overlapping week from previous state that had a goal configured.
            midweek_datetime = start_datetime + (end_datetime - start_datetime) / 2.0
            overlapping_weeks = [w for w in all_weeks if getattr(w, 'start', None) is not None and w.start == start_datetime and getattr(w, 'goal', None) is not None and getattr(w.goal, 'total', None) is not None]
            if overlapping_weeks:
                matched_w = overlapping_weeks[-1]
                this_goal = matched_w.goal.copy() if hasattr(matched_w.goal, 'copy') else Goal(matched_w.goal)
            else:
                weeks_before = [w for w in all_weeks if getattr(w, 'start', None) is not None and w.start < midweek_datetime and getattr(w, 'goal', None) is not None and getattr(w.goal, 'total', None) is not None]
                if weeks_before:
                    most_recent_week = sorted(weeks_before, key=lambda w: w.start)[-1]
                    this_goal = most_recent_week.goal.copy() if hasattr(most_recent_week.goal, 'copy') else Goal(most_recent_week.goal)
                else:
                    weeks_with_goal = [w for w in all_weeks if getattr(w, 'goal', None) is not None and getattr(w.goal, 'total', None) is not None]
                    if weeks_with_goal:
                        fallback_week = sorted(weeks_with_goal, key=lambda w: w.start)[0]
                        this_goal = fallback_week.goal.copy() if hasattr(fallback_week.goal, 'copy') else Goal(fallback_week.goal)
                    else:
                        this_goal = Goal(None)

            if this_goal is None or not isinstance(this_goal, Goal):
                this_goal = Goal(this_goal) if isinstance(this_goal, int) else Goal(None)

            # Check if there is an overlapping week in all_weeks that was skipped.
            was_skipped = any(w.start == start_datetime and getattr(w, 'skipped', False) for w in all_weeks)

            # Construct the SingleWeek object.
            this_week = SingleWeek(this_goal, start_datetime, end_datetime, this_games, skipped=was_skipped)

            # Add to previous weeks, if the end of the week has passed, instead set it to current week
            if end_datetime < TU.now():
                print(f'Adding week to previous weeks: start={this_week.start.isoformat()}, end={this_week.end.isoformat()}, goal={this_week.goal}, num_games={len(this_week.games)}\n\n')
                new_previous_weeks.append(this_week)
                start_datetime = end_datetime
            else:
                # Clear the end time for this week.
                this_week.end = None
                print(f'Setting current week: start={this_week.start.isoformat()}, end={this_week.end.isoformat() if this_week.end is not None else this_week.end}, goal={this_week.goal}, num_games={len(this_week.games)}')
                new_current_week = this_week
                break

        # Update state
        self.previous_weeks = new_previous_weeks
        self.current_week = new_current_week

class SingleWeek:
    def __init__(self, goal, start, end = None, games = None, skipped = False):
        # The goal number of games to play in a week.
        if isinstance(goal, int):
            goal = Goal(goal)
        elif goal is None:
            goal = Goal(None)
        self.goal = goal
        # The start time of the week
        self.start = start
        # The end time of the week. If None, then the week is on-going
        self.end = end
        # The list of Comp and Stadium games.
        self.games = [] if games is None else games
        self.skipped = skipped

    def getCompGames(self):
        return [g for g in self.games if isinstance(g, OverwatchGame)]

    def getStadiumGames(self):
        return [g for g in self.games if isinstance(g, StadiumGame)]

    def getTankGames(self):
        return [g for g in self.games if g.role == TANK]

    def getDpsGames(self):
        return [g for g in self.games if g.role == DPS]

    def getSupportGames(self):
        return [g for g in self.games if g.role == SUPPORT]

    def isGoalMet(self):
        # Need to meet all goals that are None to return True.
        # self.total is always non-None, the rest can be None.
        if self.goal is None:
            return False

        if isinstance(self.goal, int):
            return len(self.games) >= self.goal

        if getattr(self.goal, 'total', None) is None:
            return False

        if self.goal.total > len(self.games):
            return False
        if getattr(self.goal, 'comp', None) is not None and \
                self.goal.comp > len(self.getCompGames()):
            return False
        if getattr(self.goal, 'stadium', None) is not None and \
                self.goal.stadium > len(self.getStadiumGames()):
            return False
        if getattr(self.goal, 'tank', None) is not None and \
                self.goal.tank > len(self.getTankGames()):
            return False
        if getattr(self.goal, 'dps', None) is not None and \
                self.goal.dps > len(self.getDpsGames()):
            return False
        if getattr(self.goal, 'support', None) is not None and \
                self.goal.support > len(self.getSupportGames()):
            return False
        return True

    def getGoalTable(self):
        # ----------------------------------------------------
        # |       | Total | Comp | Stad | Tank |  DPS | Supp |
        # ----------------------------------------------------
        # | Games |    ## |   ## |   ## |   ## |   ## |   ## |
        # | Goal  |    ## |   ## |   ## |   ## |   ## |   ## |
        # ----------------------------------------------------
        if getattr(self, 'skipped', False):
            total_val = comp_val = stadium_val = tank_val = dps_val = support_val = 'SKIP'
        elif self.goal is None:
            total_val = comp_val = stadium_val = tank_val = dps_val = support_val = None
        elif isinstance(self.goal, int):
            total_val = self.goal
            comp_val = stadium_val = tank_val = dps_val = support_val = None
        else:
            total_val = self.goal.total
            comp_val = self.goal.comp
            stadium_val = self.goal.stadium
            tank_val = self.goal.tank
            dps_val = self.goal.dps
            support_val = self.goal.support

        return f'----------------------------------------------------\n' + \
               f'|       | Total | Comp | Stad | Tank |  DPS | Supp |\n' + \
               f'----------------------------------------------------\n' + \
               f'| Games |  {formatNum(len(self.games), digits=4)} | {formatNum(len(self.getCompGames()), digits=4)} | {formatNum(len(self.getStadiumGames()), digits=4)} | {formatNum(len(self.getTankGames()), digits=4)} | {formatNum(len(self.getDpsGames()), digits=4)} | {formatNum(len(self.getSupportGames()), digits=4)} |\n' + \
               f'| Goal  |  {formatNum(total_val, digits=4)} | {formatNum(comp_val, digits=4)} | {formatNum(stadium_val, digits=4)} | {formatNum(tank_val, digits=4)} | {formatNum(dps_val, digits=4)} | {formatNum(support_val, digits=4)} |\n' + \
               f'----------------------------------------------------'


class Goal:
    def __init__(self, total, comp = None, stadium = None, tank = None, dps = None, support = None):
        self.total = total
        self.comp = comp
        self.stadium = stadium
        self.tank = tank
        self.dps = dps
        self.support = support

    def displayTable(self):
        # ----------------
        # | Total   | ## |
        # | Comp    | ## |
        # | Stadium | ## |
        # | Tank    | ## |
        # | DPS     | ## |
        # | Supp    | ## |
        # ----------------
        return f'''----------------
| Total   | {formatNum(self.total, digits = 2)} |
| Comp    | {formatNum(self.comp, digits = 2)} |
| Stadium | {formatNum(self.stadium, digits = 2)} |
| Tank    | {formatNum(self.tank, digits = 2)} |
| DPS     | {formatNum(self.dps, digits = 2)} |
| Supp    | {formatNum(self.support, digits = 2)} |
----------------'''

    def copy(self):
        return Goal(self.total,
                comp = self.comp,
                stadium = self.stadium,
                tank = self.tank,
                dps = self.dps,
                support = self.support)

    def __str__(self):
        return f'GoalObj(total={self.total}, comp={self.comp}, stadium={self.stadium}, tank={self.tank}, dps={self.dps}, support={self.support})'

# Hero Challenge Sub-Feature:

class HeroChallengeDiscordCommands(app_commands.Group):
    def __init__(self, hero_challenge_manager, *args, **kwargs):
        super(HeroChallengeDiscordCommands, self).__init__(
            name='hero-challenge', *args, **kwargs)
        self.hero_challenge_manager = hero_challenge_manager

    DATE_REGEX = DATE_REGEX

    HERO_CHOICES = [
        app_commands.Choice(name=hero, value=hero)
        for hero, _ in HEROES.items()
    ]

    async def hero_autocomplete(
            self, interaction: discord.Interaction,
            current: str) -> typing.List[app_commands.Choice[str]]:
        hero_choices = [
            v for v in HeroChallengeDiscordCommands.HERO_CHOICES
        ]

        # Get the edit distance between the current string and heroes. Subtract
        # out the difference between the hero name and current string to account
        # for extra characters.
        hero_edit_distance = {
            hero: customEditDistance(hero, current)
            for hero, _ in HEROES.items()
        }

        # The heroes are sorted by (hero edit distance ascending, hero usage descending, hero name ascending)
        hero_choices.sort(key=lambda hero: (hero_edit_distance[hero.value], hero.value))

        if len(hero_choices) > AUTOCOMPLETE_LIMIT:
            hero_choices = hero_choices[:AUTOCOMPLETE_LIMIT]

        return hero_choices

    @app_commands.command(
        name='random-heroes',
        description='Gives some random heroes for the hero challenge.',
    )
    @app_commands.describe(
        num_heroes='The number of heroes to randomly choose. Default is 5.',
        tank='Whether or not to include Tank hereos. Default is True.',
        dps='Whether or not to include DPS hereos. Default is True.',
        support='Whether or not to include Support hereos. Default is True.',
        allow_repeats='Whether or not to include repeat heroes. Default is False.',
    )
    async def random_heroes(self,
                      interaction: discord.Interaction,
                      num_heroes: typing.Optional[int]=5,
                      tank: typing.Optional[bool]=True,
                      dps: typing.Optional[bool]=True,
                      support: typing.Optional[bool]=True,
                      allow_repeats: typing.Optional[bool] = False):
        hero_challenge_tracker = self.hero_challenge_manager.getTrackerForUser(interaction.user.id)
        heroes = hero_challenge_tracker.getRandomSetOfHeroes(
            num_heroes=num_heroes,
            tank=tank,
            dps=dps,
            support=support,
            allow_repeats=allow_repeats,
        )

        msg = ''
        if len(heroes) == 0:
            msg = 'There were no heroes that matched the input params!'
        else:
            msg = 'Choose from one of the following heroes:\n' + \
                  '\n'.join(hero_challenge_tracker.formatHeroForRandomHero(h) for h in heroes)
        await interaction.response.send_message(msg, ephemeral=True)
    
    @app_commands.command(
        name='set-hero',
        description='Updates whether a hero was used in the heoro challenge.',
    )
    @app_commands.describe(
        hero='The name of the hero to update.',
        add_or_remove='Whether or not to add or remove the hero from the given date. Default is to add.',
        date='The date to update in MM/DD/YYYY or MM/DD (year assumed to be current year) format. Default is today (in PT).'
    )
    @app_commands.autocomplete(hero=hero_autocomplete)
    @app_commands.choices(add_or_remove=[
        app_commands.Choice(name='Add', value=1),
        app_commands.Choice(name='Remove', value=0),
    ])
    async def set_hero(self,
            interaction: discord.Interaction,
            hero: str,
            add_or_remove: typing.Optional[int]=1,
            date: typing.Optional[str]=None):
        if date is None:
            # Use today as default.
            target_date = TU.today()
        else:
            # Otherwise parse date.
            target_date, _, err = parseDate(date)
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return

        hero_challenge_tracker = self.hero_challenge_manager.getTrackerForUser(interaction.user.id)
        if add_or_remove == 1:
            changed = hero_challenge_tracker.addHeroWithDate(hero, target_date)
        else:
            changed = hero_challenge_tracker.removeHeroWithDate(hero, target_date)

        if changed:
            self.hero_challenge_manager.saveTrackersToFile()
            await interaction.response.send_message('Hero challenge tracker successfully updated!', ephemeral=True)
        else:
            await interaction.response.send_message('Error when updating tracker!', ephemeral=True)

    @app_commands.command(
        name='challenge-status',
        description='Prints out the status of the challenge.',
    )
    async def challenge_status(self, interaction: discord.Interaction):
        hero_challenge_tracker = self.hero_challenge_manager.getTrackerForUser(interaction.user.id)

        # Heroes are sorted by (# of repeats (high to low), hero_name (low to high))
        sorted_heroes = sorted([(-len(ds), h) for h, ds in hero_challenge_tracker.heroes_with_date.items()])

        # TODO Use a different formating function.
        msg = 'The status of the hero challenge (sorted from most to least frequently played):\n' + \
              '\n'.join(hero_challenge_tracker.formatHeroForRandomHero(h) for _, h in sorted_heroes)

        # TODO List heroes that have been played by last time they were played.
        # TODO Group all heroes that haven't been played together.
        await interaction.response.send_message(msg, ephemeral=True)

# Tracks the hero challenge for all users.
class HeroChallengeManager:
    def __init__(self, hero_challenge_fname=HERO_CHALLENGE_FILENAME):
        self.hero_challenge_fname = hero_challenge_fname
        self.loadTrackersFromFile()

    def loadTrackersFromFile(self):
        # If file does not exist, then init self.hero_challenge_trackers to empty dict, and save to file (to create it).
        if not os.path.exists(self.hero_challenge_fname):
            self.hero_challenge_trackers = {}
            self.saveTrackersToFile()
            return

        f = open(self.hero_challenge_fname, 'rb')
        self.hero_challenge_trackers = pickle.load(f)

        for _, hct in self.hero_challenge_trackers.items():
            # Adds empty entries for any new heroes that have been added.
            hct.addMissingHeroes()

    def saveTrackersToFile(self):
        f = open(self.hero_challenge_fname, 'wb')
        pickle.dump(self.hero_challenge_trackers, f)


    def getDiscordCommands(self):
        return [HeroChallengeDiscordCommands(self)]

    def getTrackerForUser(self, user_id):
        if user_id not in self.hero_challenge_trackers:
            self.hero_challenge_trackers[user_id] = HeroChallengeTracker()
            self.saveTrackersToFile()
        return self.hero_challenge_trackers[user_id]

# Tracks the hero challenge for a single person
class HeroChallengeTracker:
    def __init__(self):
        # Key is a hero name, value is a list of dates where that hero was played.
        self.heroes_with_date = {}
        self.addMissingHeroes()

    def addMissingHeroes(self):
        for h, _ in HEROES.items():
            if h not in self.heroes_with_date:
                self.heroes_with_date[h] = []

    def addHeroWithDate(self, hero, date):
        if hero not in self.heroes_with_date:
            return False
        self.heroes_with_date[hero].append(date)
        return True
    
    def removeHeroWithDate(self, hero, date):
        if hero not in self.heroes_with_date:
            return False
        if date not in self.heroes_with_date[hero]:
            return False
        self.heroes_with_date[hero].remove(date)
        return True

    def getRandomSetOfHeroes(self,
            num_heroes=5,
            tank=True, dps=True, support=True,
            allow_repeats=False):
        pos_heroes = [
            h for h, r in HEROES.items()
            if ((tank and r == TANK) or (dps and r == DPS) or (support and r == SUPPORT))
            and (allow_repeats or len(self.heroes_with_date[h]) == 0)
        ]
        # TODO Change how the heroes are chosen to take into account roles (i.e. ensure that all roles are represented), repeats (weight each hero by how often they have been chosen in the past), and previous roles (prefer roles based on how recently they were played).
        return random.sample(pos_heroes, min(num_heroes, len(pos_heroes)))

    def formatHeroForRandomHero(self, hero):
        if hero not in self.heroes_with_date:
            return f'- Error with {hero}: not found in heroes_with_date'
        if len(self.heroes_with_date[hero]) == 0:
            return f'- {hero}'
        if len(self.heroes_with_date[hero]) > 0:
            plural = 's' if len(self.heroes_with_date[hero]) >= 2 else ''
            date_list = ', '.join(d.strftime('%x') for d in self.heroes_with_date[hero])
            return f'- {hero} (Played {len(self.heroes_with_date[hero])} time{plural} on {date_list})'
    