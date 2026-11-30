# Check google calendar once per day in the morning. If there is a game that day, post when it is and include link to youbute (if available).
# Post 10 minutes before a game, check google calendar to confirm the game hasn't changed. If its happening, post reminder + link (if available).

import event_calendar as EC
import time_utils as TU

import discord
from discord import app_commands
import os
import pickle
import json
from datetime import datetime, timedelta
import logging
import asyncio
import typing
from icalevents.icalevents import events
import re
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET


PWHL_YOUTUBE_RSS_URL = 'https://www.youtube.com/feeds/videos.xml?channel_id=UCNKUkQV2R0JKakyE1vuC1lQ'
PWHL_HOCKEYTECH_BASE_URL = 'https://lscluster.hockeytech.com/feed/index.php'
PWHL_HOCKEYTECH_KEY = '446521baf8c38984'
PWHL_HOCKEYTECH_CLIENT_CODE = 'pwhl'

PWHL_TEAMS = {
    'boston': ('bos', 'boston', 'fleet'),
    'detroit': ('det', 'detroit', 'clutch'),
    'hamilton': ('ham', 'hamilton', 'havoc'),
    'minnesota': ('min', 'minnesota', 'frost'),
    'montreal': ('mtl', 'montreal', 'victoire'),
    'new_york': ('ny', 'nyc', 'nys', 'new york', 'sirens'),
    'ottawa': ('ott', 'ottawa', 'charge'),
    'san_jose': ('sj', 'sjs', 'san jose', 'sea lions', 'sealions'),
    'seattle': ('sea', 'seattle', 'torrent'),
    'toronto': ('tor', 'toronto', 'sceptres'),
    'vancouver': ('van', 'vancouver', 'goldeneyes'),
    'vegas': ('vgs', 'lv', 'las', 'veg', 'vgk', 'las vegas', 'vegas', 'vanguards'),
}

PWHL_TEAM_DISPLAY_NAMES = {
    'boston': 'Boston Fleet',
    'detroit': 'Detroit Clutch',
    'hamilton': 'Hamilton Havoc',
    'minnesota': 'Minnesota Frost',
    'montreal': 'Montréal Victoire',
    'new_york': 'New York Sirens',
    'ottawa': 'Ottawa Charge',
    'san_jose': 'San Jose Sea Lions',
    'seattle': 'Seattle Torrent',
    'toronto': 'Toronto Sceptres',
    'vancouver': 'Vancouver Goldeneyes',
    'vegas': 'Vegas Vanguards',
}

PWHL_HOME_CITIES = {
    'boston': {'boston', 'lowell'},
    'detroit': {'detroit'},
    'hamilton': {'hamilton'},
    'minnesota': {'st paul', 'saint paul', 'minneapolis'},
    'montreal': {'montreal', 'laval'},
    'new_york': {'newark', 'new york', 'bridgeport', 'elmont'},
    'ottawa': {'ottawa'},
    'san_jose': {'san jose'},
    'seattle': {'seattle'},
    'toronto': {'toronto'},
    'vancouver': {'vancouver'},
    'vegas': {'las vegas', 'vegas', 'henderson'},
}

PWHL_TEAM_CHOICES = [
    app_commands.Choice(name=display_name, value=team_id)
    for team_id, display_name in sorted(PWHL_TEAM_DISPLAY_NAMES.items(), key=lambda item: item[1])
]

DEFAULT_REMINDER_MINUTES = 10

NON_GAME_VIDEO_PATTERNS = re.compile(
    r'\b(?:highlights?|recap|condensed|post\s*game|pre\s*game|press\s+conference|'
    r'interview|mic\s*d\s+up|scouting\s+report|bts|behind\s+the\s+scenes|podcast)\b'
)


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text or '')
    ascii_text = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', ' ', ascii_text.lower()).strip()


def _extract_pwhl_teams(text: str) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()

    found = set()
    # Match and strip multi-word aliases first so phrases like "sea lions"
    # do not falsely match single-word aliases like "sea" (Seattle).
    remaining = norm
    for team_id, aliases in PWHL_TEAMS.items():
        for alias in aliases:
            if ' ' in alias and re.search(rf'\b{re.escape(alias)}\b', remaining):
                found.add(team_id)
                remaining = re.sub(rf'\b{re.escape(alias)}\b', ' ', remaining)

    tokens = set(remaining.split())
    for team_id, aliases in PWHL_TEAMS.items():
        if team_id in found:
            continue
        for alias in aliases:
            if ' ' not in alias and alias in tokens:
                found.add(team_id)
                break

    return found


def parse_matchup_teams(summary: str) -> tuple[str | None, str | None]:
    """Return `(away_team_id, home_team_id)` parsed from a summary like `'Away @ Home'`."""
    if not summary:
        return None, None

    if '@' in summary:
        away_part, home_part = summary.split('@', 1)
    else:
        parts = re.split(r'\bat\b', summary, maxsplit=1, flags=re.IGNORECASE)
        if len(parts) != 2:
            return None, None
        away_part, home_part = parts

    away_teams = _extract_pwhl_teams(away_part)
    home_teams = _extract_pwhl_teams(home_part)
    away_team = next(iter(away_teams)) if len(away_teams) == 1 else None
    home_team = next(iter(home_teams)) if len(home_teams) == 1 else None
    return away_team, home_team


def extract_city_from_location(location: str | None) -> str | None:
    if not location:
        return None
    loc = location.strip()
    if not loc:
        return None
    if '|' in loc:
        city = loc.split('|')[-1].strip()
    else:
        city = loc
    if not city or _normalize_text(city) in ('', 'tbd', 'tba'):
        return None
    return city


def get_takeover_city(summary: str, location: str | None) -> str | None:
    """Return the neutral city name if the game is played outside the home team's expected cities."""
    _, home_team = parse_matchup_teams(summary)
    if home_team is None or home_team not in PWHL_HOME_CITIES:
        return None

    city = extract_city_from_location(location)
    if not city:
        return None

    if _normalize_text(city) not in PWHL_HOME_CITIES[home_team]:
        return city
    return None


def get_special_location_note(summary: str, location: str | None) -> str | None:
    """Return a formatted venue note for Takeover games, Madison Square Garden, or TBD locations."""
    if not location or not location.strip():
        return None

    norm_loc = _normalize_text(location)
    if norm_loc in ('tbd', 'tba'):
        return '(location TBD)'

    if 'madison square garden' in norm_loc:
        return '(at Madison Square Garden)'

    takeover_city = get_takeover_city(summary, location)
    if takeover_city:
        return f'(in {takeover_city})'

    return None


def _title_matches_date(norm_title: str, game_date: datetime) -> tuple[bool, bool]:
    """Returns (matches_date, has_conflicting_date)."""
    month_full = game_date.strftime('%B').lower()
    month_abbr = game_date.strftime('%b').lower()
    day = str(game_date.day)
    month_num = str(game_date.month)
    year = str(game_date.year)

    date_with_year = (
        re.search(rf'\b(?:{month_full}|{month_abbr})\s+0?{day}\s+{year}\b', norm_title)
        or re.search(rf'\b0?{month_num}\s+0?{day}\s+{year}\b', norm_title)
        or re.search(rf'\b{year}\s+0?{month_num}\s+0?{day}\b', norm_title)
    )
    if date_with_year:
        return True, False

    years_in_title = re.findall(r'\b(20\d{2})\b', norm_title)
    other_years = [y for y in years_in_title if y != year]
    if not other_years and re.search(rf'\b(?:{month_full}|{month_abbr})\s+0?{day}\b', norm_title):
        return True, False

    # Check if the title mentions a different month+day or a different year
    all_months = (
        r'january|february|march|april|may|june|july|august|september|october|november|december|'
        r'jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec'
    )
    has_other_date = bool(other_years) or bool(re.search(rf'\b(?:{all_months})\s+\d{{1,2}}\b', norm_title))
    return False, has_other_date


def find_pwhl_youtube_link_from_rss(xml_data: bytes, summary: str, game_date: datetime):
    root = ET.fromstring(xml_data)
    ns = {'yt': 'http://www.youtube.com/xml/schemas/2015', 'atom': 'http://www.w3.org/2005/Atom'}

    summary_teams = _extract_pwhl_teams(summary)
    summary_norm = _normalize_text(summary)
    stop_words = {'the', 'and', 'for', 'pwhl', 'game', 'live', 'hockey', 'at', 'vs'}
    summary_keywords = {w for w in summary_norm.split() if len(w) >= 3 and w not in stop_words}

    best_match = None
    best_score = -1

    for entry in root.findall('atom:entry', ns):
        title_elem = entry.find('atom:title', ns)
        link_elem = entry.find('atom:link', ns)
        if title_elem is None or not title_elem.text or link_elem is None:
            continue

        link = link_elem.attrib.get('href', '')
        if not link or '/shorts/' in link.lower():
            continue

        title = title_elem.text
        norm_title = _normalize_text(title)
        if NON_GAME_VIDEO_PATTERNS.search(norm_title):
            continue

        title_teams = _extract_pwhl_teams(title)
        date_matches, has_conflicting_date = _title_matches_date(norm_title, game_date)
        is_matchup = '@' in title or bool(re.search(r'\b(?:at|vs)\b', norm_title))

        # Check published date for dateless livestream fallback
        published_near_game = False
        pub_elem = entry.find('atom:published', ns)
        if pub_elem is not None and pub_elem.text:
            try:
                pub_dt = datetime.fromisoformat(pub_elem.text)
                published_near_game = abs((pub_dt.date() - game_date.date()).days) <= 7
            except ValueError:
                pass

        score = 0
        if len(summary_teams) >= 2:
            # Standard game matchup: require all teams from summary to be in the video title.
            if not summary_teams.issubset(title_teams):
                continue
            if date_matches:
                score += 20
            elif not has_conflicting_date and is_matchup and published_near_game:
                score += 10
            else:
                continue
        elif len(summary_teams) == 1:
            # Single-team event: require both team and date to match.
            if not summary_teams.issubset(title_teams) or not date_matches:
                continue
            score += 15
        else:
            # Special event (e.g. All-Star Game): require date + non-trivial keyword match.
            title_tokens = set(norm_title.split())
            keyword_overlap = len(summary_keywords & title_tokens)
            if not date_matches or keyword_overlap == 0:
                continue
            score += 10 + keyword_overlap

        if is_matchup:
            score += 3
        if 'pwhl' in norm_title:
            score += 2
        if 'francais' not in norm_title and 'french' not in norm_title:
            score += 1

        if score > best_score:
            best_score = score
            best_match = link

    return best_match


def _hockeytech_get_json(query: str, timeout: int = 10):
    url = f'{PWHL_HOCKEYTECH_BASE_URL}?key={PWHL_HOCKEYTECH_KEY}&client_code={PWHL_HOCKEYTECH_CLIENT_CODE}&fmt=json&{query}'
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw = response.read().decode('utf-8').strip()
    if raw.startswith('(') and raw.endswith(')'):
        raw = raw[1:-1]
    return json.loads(raw)


def _get_current_pwhl_regular_season_id(today_date=None) -> str | None:
    data = _hockeytech_get_json('feed=modulekit&view=seasons')
    seasons = data.get('SiteKit', {}).get('Seasons', [])
    regular_seasons = [s for s in seasons if str(s.get('career')) == '1' and str(s.get('playoff')) == '0']
    if not regular_seasons:
        return seasons[0].get('season_id') if seasons else None

    today_iso = (today_date or TU.today()).isoformat()
    for s in regular_seasons:
        start_d = s.get('start_date') or ''
        end_d = s.get('end_date') or ''
        if start_d and end_d and start_d <= today_iso <= end_d:
            return str(s['season_id'])

    return str(regular_seasons[0]['season_id'])


def fetch_pwhl_standings(season_id: str | None = None, today_date=None) -> list[dict]:
    if season_id is None:
        season_id = _get_current_pwhl_regular_season_id(today_date=today_date)
    if not season_id:
        return []

    data = _hockeytech_get_json(
        f'feed=statviewfeed&view=teams&groupTeamsBy=division&context=overall&site_id=0&season={season_id}&special=false&league_id=1&lang=en'
    )
    if not data or not isinstance(data, list):
        return []

    rows = []
    for section in data[0].get('sections', []):
        for item in section.get('data', []):
            row = item.get('row')
            if isinstance(row, dict) and row.get('name'):
                rows.append(row)
    return rows


def format_pwhl_standings_table(rows: list[dict]) -> str:
    if not rows:
        return ""

    def _int(val, default=0):
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    sorted_rows = sorted(
        rows,
        key=lambda r: (
            -_int(r.get('points')),
            _int(r.get('overall_rank'), 999),
            -_int(r.get('regulation_wins')),
            -(_int(r.get('goals_for')) - _int(r.get('goals_against'))),
            str(r.get('name', '')),
        ),
    )

    columns = [
        ('Team', lambda r: str(r.get('name', '')).strip(), '<'),
        ('GP', lambda r: str(_int(r.get('games_played'))), '>'),
        ('PTS', lambda r: str(_int(r.get('points'))), '>'),
        ('W', lambda r: str(_int(r.get('regulation_wins'))), '>'),
        ('OTW', lambda r: str(_int(r.get('non_reg_wins'))), '>'),
        ('L', lambda r: str(_int(r.get('losses'))), '>'),
        ('OTL', lambda r: str(_int(r.get('non_reg_losses'))), '>'),
        ('GF', lambda r: str(_int(r.get('goals_for'))), '>'),
        ('GA', lambda r: str(_int(r.get('goals_against'))), '>'),
    ]

    formatted_data = [[getter(r) for _, getter, _ in columns] for r in sorted_rows]
    widths = [
        max(len(header), *(len(row[i]) for row in formatted_data))
        for i, (header, _, _) in enumerate(columns)
    ]

    header_line = '| ' + ' | '.join(
        f'{header:{align}{widths[i]}}' for i, (header, _, align) in enumerate(columns)
    ) + ' |'
    border = '-' * len(header_line)

    table_lines = [border, header_line, border]
    for row in formatted_data:
        table_lines.append(
            '| ' + ' | '.join(
                f'{val:{align}{widths[i]}}' for i, (val, (_, _, align)) in enumerate(zip(row, columns))
            ) + ' |'
        )
    table_lines.append(border)

    return '**PWHL Standings**\n```\n' + '\n'.join(table_lines) + '\n```'

class HockeyCalendarDiscordCommands(app_commands.Group):
    def __init__(self, manager):
        super().__init__(name='hockey', description='Commands for the hockey calendar.')
        self.manager = manager

    @app_commands.command(name='bind-hockey-calendar', description='Starts the hockey calendar notifications in this channel.')
    @app_commands.describe(
        ical_link='The iCal link (.ics). In Google Calendar: Calendar Settings -> Integrate Calendar -> Secret/Public address in iCal format'
    )
    async def bind_hockey_calendar(self, interaction: discord.Interaction, ical_link: str):
        self.manager.bind_hockey_calendar(interaction.channel_id, ical_link)
        await interaction.response.send_message(f'Hockey calendar notifications will be posted in this channel for calendar {ical_link}.', ephemeral=True)

    @app_commands.command(name='add-pwhl-team', description='Add a PWHL team to pre-game reminder alerts.')
    @app_commands.describe(team='The PWHL team to track for pre-game reminders.')
    @app_commands.choices(team=PWHL_TEAM_CHOICES)
    async def add_pwhl_team(self, interaction: discord.Interaction, team: app_commands.Choice[str]):
        added = self.manager.add_tracked_team(team.value)
        if added:
            header = f'Added **{team.name}** to pre-game reminders.'
        else:
            header = f'**{team.name}** is already tracked for pre-game reminders.'
        await interaction.response.send_message(f'{header}\n\n{self.manager.format_reminder_settings()}', ephemeral=True)

    @app_commands.command(name='remove-pwhl-team', description='Remove a PWHL team from pre-game reminder alerts.')
    @app_commands.describe(team='The PWHL team to stop tracking for pre-game reminders.')
    @app_commands.choices(team=PWHL_TEAM_CHOICES)
    async def remove_pwhl_team(self, interaction: discord.Interaction, team: app_commands.Choice[str]):
        removed = self.manager.remove_tracked_team(team.value)
        if removed:
            header = f'Removed **{team.name}** from pre-game reminders.'
        else:
            header = f'**{team.name}** was not in the tracked teams list.'
        await interaction.response.send_message(f'{header}\n\n{self.manager.format_reminder_settings()}', ephemeral=True)

    @app_commands.command(name='reminders', description='View tracked teams and pre-game reminder settings, or update alert lead time.')
    @app_commands.describe(
        minutes_before='Optional: minutes before puck drop to send the reminder (1-720).'
    )
    async def reminders(
        self,
        interaction: discord.Interaction,
        minutes_before: typing.Optional[app_commands.Range[int, 1, 720]] = None,
    ):
        prefix = ''
        if minutes_before is not None:
            self.manager.set_reminder_minutes(minutes_before)
            unit = 'minute' if minutes_before == 1 else 'minutes'
            prefix = f'Updated pre-game reminder alert time to **{minutes_before} {unit}** before puck drop.\n\n'
        await interaction.response.send_message(f'{prefix}{self.manager.format_reminder_settings()}', ephemeral=True)


class HockeyCalendarManager:
    def __init__(self, discord_client=None, event_calendar=None, hockey_calendar_fname='data/hockey_calendar.pkl'):
        if discord_client is None:
            raise Exception('No discord client provided.')
        self.discord_client = discord_client
        if event_calendar is None:
            raise Exception('No event calendar provided.')
        self.event_calendar = event_calendar

        self.hockey_calendar_fname = hockey_calendar_fname
        self.channel_id = None
        self.ical_link = None
        self.tracked_teams = set()
        self.reminder_minutes = DEFAULT_REMINDER_MINUTES
        self.daily_check_scheduled = False
        self.reminder_generation = 0
        self.sent_reminders = set()

        self.load()

    def load(self):
        if not os.path.exists(self.hockey_calendar_fname):
            self.save()
            return

        with open(self.hockey_calendar_fname, 'rb') as f:
            data = pickle.load(f)

        if isinstance(data, dict):
            self.channel_id = data.get('channel_id')
            self.ical_link = data.get('ical_link')
            self.tracked_teams = {t for t in data.get('tracked_teams', []) if t in PWHL_TEAMS}
            self.reminder_minutes = data.get('reminder_minutes', DEFAULT_REMINDER_MINUTES)
        else:
            # Backwards compatibility with legacy (channel_id, ical_link) tuple format
            self.channel_id, self.ical_link = data
            self.tracked_teams = set()
            self.reminder_minutes = DEFAULT_REMINDER_MINUTES

        logging.info(
            'hockey_calendar.load(): channel_id = %s, ical_link = %s, tracked_teams = %s, reminder_minutes = %s',
            self.channel_id, self.ical_link, sorted(self.tracked_teams), self.reminder_minutes,
        )

        if self.channel_id is not None and self.ical_link is not None:
            self.startDailyCheck()
            if self.tracked_teams:
                self._queue_reminder_sync()

    def save(self):
        logging.info(
            'hockey_calendar.save(): channel_id = %s, ical_link = %s, tracked_teams = %s, reminder_minutes = %s',
            self.channel_id, self.ical_link, sorted(self.tracked_teams), self.reminder_minutes,
        )
        parent_dir = os.path.dirname(self.hockey_calendar_fname)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        payload = {
            'channel_id': self.channel_id,
            'ical_link': self.ical_link,
            'tracked_teams': sorted(self.tracked_teams),
            'reminder_minutes': self.reminder_minutes,
        }
        with open(self.hockey_calendar_fname, 'wb') as f:
            pickle.dump(payload, f)

    def getDiscordCommands(self):
        return [HockeyCalendarDiscordCommands(self)]

    def bind_hockey_calendar(self, channel_id: int, ical_link: str):
        self.channel_id = channel_id
        self.ical_link = ical_link
        self.save()

        # Start the daily check and refresh today's pre-game reminders if teams are tracked
        self.startDailyCheck()
        if self.tracked_teams:
            self._queue_reminder_sync()

    def add_tracked_team(self, team_id: str) -> bool:
        if team_id not in PWHL_TEAMS:
            raise ValueError(f'Unknown PWHL team: {team_id}')
        if team_id in self.tracked_teams:
            return False
        self.tracked_teams.add(team_id)
        self.save()
        if self.channel_id is not None and self.ical_link is not None:
            self._queue_reminder_sync()
        return True

    def remove_tracked_team(self, team_id: str) -> bool:
        if team_id not in self.tracked_teams:
            return False
        self.tracked_teams.remove(team_id)
        self.save()
        if self.channel_id is not None and self.ical_link is not None:
            self._queue_reminder_sync()
        return True

    def set_reminder_minutes(self, minutes_before: int):
        if minutes_before < 1:
            raise ValueError('reminder_minutes must be at least 1')
        self.reminder_minutes = int(minutes_before)
        self.save()
        if self.channel_id is not None and self.ical_link is not None and self.tracked_teams:
            self._queue_reminder_sync()

    def get_tracked_team_names(self) -> list[str]:
        return sorted(PWHL_TEAM_DISPLAY_NAMES[t] for t in self.tracked_teams if t in PWHL_TEAM_DISPLAY_NAMES)

    def format_reminder_settings(self) -> str:
        unit = 'minute' if self.reminder_minutes == 1 else 'minutes'
        team_names = self.get_tracked_team_names()
        teams_str = ', '.join(team_names) if team_names else 'None (pre-game reminders disabled)'
        return (
            '**Pre-game Reminder Settings**\n'
            f'- **Alert time:** {self.reminder_minutes} {unit} before puck drop\n'
            f'- **Tracked teams:** {teams_str}'
        )

    def _queue_reminder_sync(self):
        # Invalidate any previously scheduled reminders and queue a fresh sync for today.
        self.reminder_generation += 1
        generation = self.reminder_generation
        self.event_calendar.addEvent(
            EC.Event(TU.now(), lambda gen=generation: self.syncTodaysReminders(expected_generation=gen))
        )

    def startDailyCheck(self):
        if self.daily_check_scheduled:
            logging.info('startDailyCheck(): daily check is already scheduled, skipping duplicate.')
            return
        self.daily_check_scheduled = True
        self.event_calendar.addEvent(EC.Event(self.getNextDailyCheckTime(), self.dailyCheck))

    def getNextDailyCheckTime(self):
        now = TU.now()
        et = TU.next_daily_time(hour=8, reference_dt=now, include_today=True)

        logging.info('getNextDailyCheckTime(): now = %s, et = %s', now.isoformat(), et.isoformat())
        return et

    async def get_pwhl_youtube_link(self, summary: str, game_date: datetime):
        loop = asyncio.get_running_loop()
        def _fetch():
            try:
                req = urllib.request.Request(PWHL_YOUTUBE_RSS_URL, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=10) as response:
                    xml_data = response.read()
                    return find_pwhl_youtube_link_from_rss(xml_data, summary, game_date)
            except Exception as e:
                logging.error(f'Error fetching YouTube link: {e}')
                return None

        return await loop.run_in_executor(None, _fetch)

    async def get_pwhl_standings(self, today_date=None) -> str:
        loop = asyncio.get_running_loop()
        def _fetch():
            try:
                rows = fetch_pwhl_standings(today_date=today_date)
                return format_pwhl_standings_table(rows)
            except Exception as e:
                logging.error(f'Error fetching PWHL standings: {e}')
                return ""

        return await loop.run_in_executor(None, _fetch)

    @staticmethod
    def _game_key(summary: str):
        teams = frozenset(_extract_pwhl_teams(summary))
        if len(teams) >= 2:
            return ('teams', teams)
        return ('summary', _normalize_text(summary))

    async def _fetch_events_in_range(self, start_date: datetime, end_date: datetime):
        logging.info('_fetch_events_in_range(): start_date = %s, end_date = %s', start_date.isoformat(), end_date.isoformat())

        loop = asyncio.get_running_loop()
        cal_events = await loop.run_in_executor(None, lambda: events(url=self.ical_link, start=start_date, end=end_date))

        if cal_events:
            # Filter events to ensure they start between start_date (inclusive) and end_date (exclusive)
            # This handles potential timezone overlap issues from icalevents returning adjacent day's events.
            cal_events = [e for e in cal_events if start_date <= TU.to_tz(e.start) < end_date]
            cal_events.sort(key=lambda x: TU.to_tz(x.start))

        return cal_events or []

    async def _fetch_todays_events(self, now: datetime):
        start_date, end_date = TU.get_day_bounds(now)
        return await self._fetch_events_in_range(start_date, end_date)

    @staticmethod
    def _format_game_summary(e, event_pt: datetime, include_tz: bool = False) -> str:
        time_str = event_pt.strftime('%I:%M %p').lstrip('0')
        if include_tz:
            time_str += ' PT'
        location_note = get_special_location_note(e.summary, getattr(e, 'location', None))
        if location_note:
            return f"- **{e.summary}** {location_note} at {time_str}"
        return f"- **{e.summary}** at {time_str}"

    async def _format_game_line(self, e, event_pt: datetime) -> str:
        line = self._format_game_summary(e, event_pt, include_tz=False)

        yt_link = await self.get_pwhl_youtube_link(e.summary, event_pt)
        logging.info('_format_game_line(): get_pwhl_youtube_link(summary = %s, event_pt = %s) -> yt_link = %s', e.summary, event_pt.isoformat(), yt_link)
        if yt_link:
            line += f" - [watch here](<{yt_link}>)"

        return line

    @classmethod
    def _format_weekly_update(cls, upcoming_events, week_start_date, week_end_date) -> str:
        if not upcoming_events:
            return ""

        start_label = week_start_date.strftime('%b %d').replace(' 0', ' ')
        end_label = week_end_date.strftime('%b %d').replace(' 0', ' ')
        lines = [f"**Upcoming PWHL Games ({start_label} – {end_label})**"]

        current_day = None
        for e in upcoming_events:
            event_pt = TU.to_tz(e.start)
            event_day = event_pt.date()
            if event_day != current_day:
                current_day = event_day
                day_label = event_pt.strftime('%A, %b %d').replace(' 0', ' ')
                lines.append(f"**{day_label}**")
            lines.append(cls._format_game_summary(e, event_pt, include_tz=True))

        return "\n".join(lines) + "\n"

    async def _send_to_channel(self, msg: str, log_context: str = 'calendar message'):
        if not msg:
            return
        try:
            channel = self.discord_client.get_channel(self.channel_id)
            if not channel:
                logging.error(f'Could not find Discord channel with ID {self.channel_id}')
                return

            # Split cleanly on line boundaries if message exceeds Discord's 2000-char limit
            max_len = 2000
            if len(msg) <= max_len:
                await channel.send(msg)
                return

            chunk = ""
            for line in msg.splitlines(keepends=True):
                if len(chunk) + len(line) > max_len and chunk:
                    await channel.send(chunk.rstrip('\n'))
                    chunk = line
                else:
                    chunk += line
            if chunk.strip():
                await channel.send(chunk.rstrip('\n'))
        except Exception as e:
            logging.error(f'Error sending {log_context} to channel {self.channel_id}: {e}')

    def _schedule_reminders_for_events(self, cal_events, now: datetime):
        self.reminder_generation += 1
        generation = self.reminder_generation

        if not self.tracked_teams or not cal_events:
            return

        today_date = now.date()
        self.sent_reminders = {entry for entry in self.sent_reminders if entry[0] == today_date}

        for e in cal_events:
            game_teams = _extract_pwhl_teams(e.summary)
            if not (game_teams & self.tracked_teams):
                continue

            event_pt = TU.to_tz(e.start)
            if event_pt <= now:
                continue

            game_key = self._game_key(e.summary)
            if (event_pt.date(), game_key) in self.sent_reminders:
                continue

            reminder_time = event_pt - timedelta(minutes=self.reminder_minutes)
            logging.info(
                '_schedule_reminders_for_events(): scheduling reminder for %s at %s (game at %s, gen=%s)',
                e.summary, reminder_time.isoformat(), event_pt.isoformat(), generation,
            )
            self.event_calendar.addEvent(
                EC.Event(
                    reminder_time,
                    self._make_reminder_callback(game_key, e.summary, event_pt, generation),
                )
            )

    def _make_reminder_callback(self, game_key, expected_summary: str, expected_start: datetime, generation: int):
        async def _callback():
            return await self.preGameReminder(game_key, expected_summary, expected_start, generation)
        return _callback

    async def syncTodaysReminders(self, expected_generation: int | None = None):
        if expected_generation is not None and expected_generation != self.reminder_generation:
            return None
        if self.channel_id is None or self.ical_link is None or not self.tracked_teams:
            return None

        now = TU.now()
        try:
            cal_events = await self._fetch_todays_events(now)
            self._schedule_reminders_for_events(cal_events, now)
        except Exception as e:
            logging.error(f'Error syncing today\'s hockey reminders: {e}')
        return None

    async def preGameReminder(self, game_key, expected_summary: str, expected_start: datetime, generation: int):
        if generation != self.reminder_generation:
            logging.info('preGameReminder(): ignoring stale reminder for %s (gen=%s, current=%s)', expected_summary, generation, self.reminder_generation)
            return None

        if self.channel_id is None or self.ical_link is None or not self.tracked_teams:
            return None

        now = TU.now()
        try:
            cal_events = await self._fetch_todays_events(now)
        except Exception as e:
            logging.error(f'Error re-checking calendar for pre-game reminder ({expected_summary}): {e}')
            return None

        matching = [e for e in cal_events if self._game_key(e.summary) == game_key]
        if not matching:
            logging.info('preGameReminder(): game %s is no longer on today\'s calendar, skipping reminder.', expected_summary)
            return None

        # Pick the closest matching game by start time (handles rare doubleheaders)
        matched_event = min(matching, key=lambda e: abs((TU.to_tz(e.start) - expected_start).total_seconds()))
        if not (_extract_pwhl_teams(matched_event.summary) & self.tracked_teams):
            logging.info('preGameReminder(): teams for %s are no longer tracked, skipping.', matched_event.summary)
            return None

        actual_start = TU.to_tz(matched_event.start)
        updated_reminder_time = actual_start - timedelta(minutes=self.reminder_minutes)

        # If the game was moved later, reschedule instead of alerting early
        if updated_reminder_time > now + timedelta(seconds=60):
            logging.info(
                'preGameReminder(): game %s moved to %s, rescheduling reminder for %s.',
                matched_event.summary, actual_start.isoformat(), updated_reminder_time.isoformat(),
            )
            return EC.Event(
                updated_reminder_time,
                self._make_reminder_callback(game_key, matched_event.summary, actual_start, generation),
            )

        # Skip if the game already started more than 5 minutes ago
        if now > actual_start + timedelta(minutes=5):
            logging.info('preGameReminder(): game %s already started at %s, skipping.', matched_event.summary, actual_start.isoformat())
            return None

        reminder_id = (actual_start.date(), game_key)
        if reminder_id in self.sent_reminders:
            return None

        self.sent_reminders = {entry for entry in self.sent_reminders if entry[0] == actual_start.date()}
        self.sent_reminders.add(reminder_id)

        mins_until = max(0, round((actual_start - now).total_seconds() / 60))
        if mins_until > 1:
            header = f"**PWHL Game Starting in {mins_until} Minutes!**\n"
        elif mins_until == 1:
            header = "**PWHL Game Starting in 1 Minute!**\n"
        else:
            header = "**PWHL Game Starting Now!**\n"

        game_line = await self._format_game_line(matched_event, actual_start)
        msg = f"{header}{game_line}"
        await self._send_to_channel(msg, log_context='pre-game reminder')

        return None

    async def _send_sections_to_channel(self, sections: list[str], log_context: str = 'calendar message'):
        clean_sections = [s.rstrip('\n') for s in sections if s and s.strip()]
        if not clean_sections:
            return

        # Pack whole sections into <=2000-char messages so code blocks (e.g. Standings) are never split mid-block.
        max_len = 2000
        batched = []
        current = ""
        for sec in clean_sections:
            candidate = f"{current}\n\n{sec}" if current else sec
            if len(candidate) <= max_len:
                current = candidate
            else:
                if current:
                    batched.append(current)
                current = sec
        if current:
            batched.append(current)

        for msg in batched:
            await self._send_to_channel(msg, log_context=log_context)

    async def dailyCheck(self):
        # Stops the daily check if channel_id or ical_link is not set.
        if self.channel_id is None or self.ical_link is None:
            self.daily_check_scheduled = False
            return

        now = TU.now()
        today_msg = ""
        standings_msg = ""
        weekly_msg = ""

        try:
            start_today, end_today = TU.get_day_bounds(now)
            is_thursday = (now.weekday() == 3)

            if is_thursday:
                end_weekly = TU.combine_in_tz(now.date() + timedelta(days=8))
                all_events = await self._fetch_events_in_range(start_today, end_weekly)
                today_events = [e for e in all_events if TU.to_tz(e.start) < end_today]
                upcoming_events = [e for e in all_events if TU.to_tz(e.start) >= end_today]
            else:
                today_events = await self._fetch_events_in_range(start_today, end_today)
                upcoming_events = []

            if today_events:
                today_msg = "**PWHL Games Today!**\n"
                for e in today_events:
                    logging.info('dailyCheck(): event = %s', e)
                    event_pt = TU.to_tz(e.start)
                    today_msg += await self._format_game_line(e, event_pt) + "\n"

                self._schedule_reminders_for_events(today_events, now)

            if is_thursday and (today_events or upcoming_events):
                standings_msg = await self.get_pwhl_standings(today_date=now.date())

            if is_thursday and upcoming_events:
                weekly_msg = self._format_weekly_update(
                    upcoming_events,
                    week_start_date=now.date() + timedelta(days=1),
                    week_end_date=now.date() + timedelta(days=7),
                )

        except Exception as e:
            logging.error(f'Error fetching hockey calendar events: {e}')

        await self._send_sections_to_channel(
            [today_msg, standings_msg, weekly_msg],
            log_context='daily calendar message',
        )

        return EC.Event(self.getNextDailyCheckTime(), self.dailyCheck)

        
        

