"""Fantasy PWHL 2-user head-to-head Discord bot feature for MemebotV2."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import asyncio
import json
import logging
import os
import typing

import discord
from discord import app_commands

import event_calendar as EC
import hockey_calendar as HC
import pwhl_api
import time_utils as TU

logger = logging.getLogger(__name__)

MAX_USERS = 2
POSITION_LIMITS = {'F': 3, 'D': 2, 'G': 1}
POSITION_KEYS = {'F': 'forwards', 'D': 'defense', 'G': 'goalie'}
TOTAL_LINEUP_SLOTS = sum(POSITION_LIMITS.values())
MAX_CONSECUTIVE_WEEKS = 2
LEADERS_PAGE_SIZE = 20
AUTOCOMPLETE_LIMIT = 25

DEFAULT_FANTASY_STATE_PATH = 'data/fantasy_pwhl.json'
DEFAULT_PLAYER_CACHE_PATH = 'data/pwhl_players_cache.json'


# ---------------------------------------------------------------------------
# Versioned Scoring Registry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScoringVersion:
    version_id: str
    name: str
    description: str
    effective_start_date: str  # YYYY-MM-DD (inclusive)
    effective_end_date: str | None  # YYYY-MM-DD (inclusive) or None if open-ended
    score_skater_fn: typing.Callable[[dict], tuple[float, str]]
    score_goalie_fn: typing.Callable[[dict], tuple[float, str]]

    def is_effective_on(self, target_date: date) -> bool:
        iso = target_date.isoformat()
        if iso < self.effective_start_date:
            return False
        if self.effective_end_date is not None and iso > self.effective_end_date:
            return False
        return True


def _score_skater_v1(stats: dict) -> tuple[float, str]:
    g = int(stats.get('goals', 0))
    a = int(stats.get('assists', 0))
    ppp = int(stats.get('ppp', 0))
    shp = int(stats.get('shp', 0))
    sog = int(stats.get('shots', 0))
    blk = int(stats.get('blocked_shots', 0))
    hit = int(stats.get('hits', 0))

    score = round(
        g * 3.0
        + a * 2.0
        + ppp * 0.5
        + shp * 1.0
        + sog * 0.4
        + blk * 0.5
        + hit * 0.2,
        2,
    )

    parts = []
    if g:
        parts.append(f'{g}G')
    if a:
        parts.append(f'{a}A')
    if ppp:
        parts.append(f'{ppp}PPP')
    if shp:
        parts.append(f'{shp}SHP')
    if sog:
        parts.append(f'{sog}SOG')
    if blk:
        parts.append(f'{blk}BLK')
    if hit:
        parts.append(f'{hit}HIT')
    summary = ', '.join(parts) if parts else '0 stats'
    return score, summary


def _score_goalie_v1(stats: dict) -> tuple[float, str]:
    sv = int(stats.get('saves', 0))
    ga = int(stats.get('goals_against', 0))
    is_win = bool(stats.get('is_win', False))
    is_so = bool(stats.get('is_shutout', False))

    score = round(
        sv * 0.25
        - ga * 1.5
        + (3.0 if is_win else 0.0)
        + (3.0 if is_so else 0.0),
        2,
    )

    parts = [f'{sv}SV', f'{ga}GA']
    if is_win:
        parts.append('W')
    if is_so:
        parts.append('SO')
    return score, ', '.join(parts)


SCORING_VERSIONS: list[ScoringVersion] = [
    ScoringVersion(
        version_id='v1',
        name='Season 4 Default (v1)',
        description=(
            '**Skaters (F & D):** G `+3.0`, A `+2.0`, PPP `+0.5`, SHP `+1.0`, '
            'SOG `+0.4`, BLK `+0.5`, HIT `+0.2`\n'
            '**Goalies:** SV `+0.25`, GA `-1.5`, W `+3.0`, SO `+3.0` (negative scores allowed)'
        ),
        effective_start_date='2025-01-01',
        effective_end_date=None,
        score_skater_fn=_score_skater_v1,
        score_goalie_fn=_score_goalie_v1,
    ),
]


def get_scoring_version_for_date(
    target_date: date,
    versions: list[ScoringVersion] | None = None,
) -> ScoringVersion:
    registry = versions if versions is not None else SCORING_VERSIONS
    for ver in reversed(registry):
        if ver.is_effective_on(target_date):
            return ver
    return registry[-1]


def get_scoring_version_by_id(
    version_id: str,
    versions: list[ScoringVersion] | None = None,
) -> ScoringVersion | None:
    registry = versions if versions is not None else SCORING_VERSIONS
    for ver in registry:
        if ver.version_id == version_id:
            return ver
    return None


# ---------------------------------------------------------------------------
# Date & Formatting Helpers
# ---------------------------------------------------------------------------

def get_friday_week_start(d: date) -> date:
    """Return the Friday (Pacific calendar date) starting the Fri-Thu week containing `d`."""
    days_since_friday = (d.weekday() - 4) % 7
    return d - timedelta(days=days_since_friday)


def format_pts(val: float) -> str:
    rounded = round(float(val), 2)
    if rounded == int(rounded):
        return f'{int(rounded)}'
    return f'{rounded:.2f}'.rstrip('0').rstrip('.')


def empty_lineup() -> dict[str, list[str]]:
    return {'forwards': [], 'defense': [], 'goalie': []}


def lineup_player_ids(lineup: dict[str, list[str]]) -> set[str]:
    return (
        set(lineup.get('forwards', []))
        | set(lineup.get('defense', []))
        | set(lineup.get('goalie', []))
    )


def _format_game_venue_note(away_name: str, home_name: str, venue_name: str) -> str:
    if not venue_name:
        return ''
    summary = f'{away_name} @ {home_name}' if away_name and home_name else ''
    note = HC.get_special_location_note(summary, venue_name)
    return f' {note}' if note else ''


def _format_schedule_entry(game: dict, team_id: str) -> str:
    start_pt = TU.to_tz(datetime.fromisoformat(game['start_pt_iso']))
    day_str = start_pt.strftime('%a %b %d').replace(' 0', ' ')
    time_str = start_pt.strftime('%I:%M %p').lstrip('0') + ' PT'
    if str(game.get('home_team_id')) == str(team_id):
        opp = f"vs {game.get('away_code') or game.get('away_name')}"
    else:
        opp = f"@ {game.get('home_code') or game.get('home_name')}"
    venue_note = _format_game_venue_note(
        game.get('away_name', ''),
        game.get('home_name', ''),
        game.get('venue_name', ''),
    )
    return f'{opp}{venue_note} ({day_str} {time_str})'


# ---------------------------------------------------------------------------
# Core Fantasy Manager
# ---------------------------------------------------------------------------

class FantasyPwhlManager:
    def __init__(
        self,
        discord_client=None,
        event_calendar=None,
        state_fname: str = DEFAULT_FANTASY_STATE_PATH,
        player_cache_fname: str = DEFAULT_PLAYER_CACHE_PATH,
        scoring_versions: list[ScoringVersion] | None = None,
        api_module=None,
    ):
        if discord_client is None:
            raise ValueError('No discord client provided.')
        if event_calendar is None:
            raise ValueError('No event calendar provided.')

        self.discord_client = discord_client
        self.event_calendar = event_calendar
        self.state_fname = state_fname
        self.player_cache_fname = player_cache_fname
        self.scoring_versions = scoring_versions if scoring_versions is not None else SCORING_VERSIONS
        self.api = api_module if api_module is not None else pwhl_api

        # Persisted fantasy state
        self.channel_id: int | None = None
        self.users: dict[str, dict] = {}  # str(user_id) -> {'name': str}
        self.weeks: dict[str, dict] = {}  # week_start_iso -> week record

        # Cached roster & schedule data
        self.players: dict[str, dict] = {}  # player_id -> player dict
        self.player_cache_meta: dict = {}
        self.schedule: list[dict] = []

        # In-memory eligible player cache for pending week autocomplete
        self.eligible_players_by_pos: dict[str, list[dict]] = {'F': [], 'D': [], 'G': []}
        self.eligible_team_ids: set[str] = set()
        self.pending_week_key: str | None = None

        # Scheduler deduplication state
        self.daily_task_scheduled = False
        self._startup_refresh_queued = False
        self._refresh_lock: asyncio.Lock | None = None
        self.lock_generation = 0
        self.scheduled_lock_iso: str | None = None

        self.load_state()
        self.load_player_cache()
        self.rebuild_eligible_cache()

        if self.channel_id is not None:
            self.start_scheduled_tasks()
        elif not self.players or not self.schedule:
            self._queue_startup_refresh()

    # -----------------------------------------------------------------------
    # Persistence
    # -----------------------------------------------------------------------

    def load_state(self):
        if not os.path.exists(self.state_fname):
            logger.info('fantasy_pwhl.load_state(): no state file at %s; starting fresh', self.state_fname)
            self.save_state()
            return

        with open(self.state_fname, 'r', encoding='utf-8') as f:
            data = json.load(f)

        self.channel_id = data.get('channel_id')
        self.users = data.get('users', {})
        self.weeks = data.get('weeks', {})
        logger.info(
            'fantasy_pwhl.load_state(): loaded channel_id=%s users=%s weeks=%d',
            self.channel_id, list(self.users.keys()), len(self.weeks),
        )

    def save_state(self):
        parent = os.path.dirname(self.state_fname)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            'channel_id': self.channel_id,
            'users': self.users,
            'weeks': self.weeks,
        }
        with open(self.state_fname, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        logger.debug(
            'fantasy_pwhl.save_state(): saved state to %s (users=%d, weeks=%d)',
            self.state_fname, len(self.users), len(self.weeks),
        )

    def load_player_cache(self):
        if not os.path.exists(self.player_cache_fname):
            logger.info('fantasy_pwhl.load_player_cache(): no cache file at %s', self.player_cache_fname)
            return
        try:
            with open(self.player_cache_fname, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.players = data.get('players', {})
            self.player_cache_meta = data.get('meta', {})
            self.schedule = data.get('schedule', [])
            logger.info(
                'fantasy_pwhl.load_player_cache(): loaded players=%d schedule_games=%d meta=%s',
                len(self.players), len(self.schedule), self.player_cache_meta,
            )
        except Exception:
            logger.exception('fantasy_pwhl.load_player_cache(): failed reading %s', self.player_cache_fname)

    def save_player_cache(self):
        parent = os.path.dirname(self.player_cache_fname)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            'meta': self.player_cache_meta,
            'players': self.players,
            'schedule': self.schedule,
        }
        with open(self.player_cache_fname, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        logger.info(
            'fantasy_pwhl.save_player_cache(): wrote players=%d schedule_games=%d to %s',
            len(self.players), len(self.schedule), self.player_cache_fname,
        )

    def getDiscordCommands(self):
        return [FantasyPwhlDiscordCommands(self)]

    # -----------------------------------------------------------------------
    # Roster, Schedule & In-Memory Eligibility Cache
    # -----------------------------------------------------------------------

    def refresh_rosters_and_schedule_sync(self, today_date: date | None = None):
        ref_date = today_date or TU.today()
        logger.info('fantasy_pwhl.refresh_rosters_and_schedule_sync(): starting refresh for %s', ref_date)

        players, meta = self.api.fetch_all_rosters(
            today_date=ref_date,
            allow_preseason_fallback=True,
        )
        schedule = self.api.fetch_schedule(season_id=meta.get('season_id'), today_date=ref_date)

        if players:
            failed_teams = set(meta.get('failed_teams') or [])
            if failed_teams and self.players:
                for pid, old_p in self.players.items():
                    if str(old_p.get('team_id')) in failed_teams and pid not in players:
                        players[pid] = old_p
            self.players = players
            self.player_cache_meta = meta
        if schedule:
            self.schedule = schedule

        self.save_player_cache()
        self.ensure_pending_week(now=TU.now())
        self.rebuild_eligible_cache()

        logger.info(
            'fantasy_pwhl.refresh_rosters_and_schedule_sync(): done players=%d schedule=%d '
            'pending_week=%s eligible_teams=%d',
            len(self.players), len(self.schedule), self.pending_week_key, len(self.eligible_team_ids),
        )

    async def refresh_rosters_and_schedule(self, today_date: date | None = None):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.refresh_rosters_and_schedule_sync(today_date=today_date))

    def _get_refresh_lock(self) -> asyncio.Lock:
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        return self._refresh_lock

    async def ensure_cache_loaded(self) -> bool:
        """Ensure player roster and schedule caches are populated; returns True if ready."""
        if self.players and self.schedule:
            return True
        async with self._get_refresh_lock():
            if self.players and self.schedule:
                return True
            try:
                await self.refresh_rosters_and_schedule()
                self._schedule_pending_lock_if_needed()
            except Exception:
                logger.exception('fantasy_pwhl.ensure_cache_loaded(): failed on-demand roster/schedule refresh')
                return False
        return bool(self.players and self.schedule)

    async def force_refresh_cache(self) -> tuple[bool, str]:
        """Force a fresh roster & schedule fetch from the PWHL API and return `(ok, summary_msg)`."""
        async with self._get_refresh_lock():
            try:
                await self.refresh_rosters_and_schedule()
                self._schedule_pending_lock_if_needed()
            except Exception as e:
                logger.exception('fantasy_pwhl.force_refresh_cache(): forced refresh failed')
                return (
                    False,
                    f'⚠️ Failed to refresh the PWHL cache (`{type(e).__name__}: {e}`).\n\n'
                    + self.format_cache_status_message(header='Fantasy PWHL — Current Cache Status'),
                )
        return True, self.format_cache_status_message(header='Fantasy PWHL — Cache Refresh Complete')

    def _games_in_week(self, week_start: date) -> list[dict]:
        week_end = week_start + timedelta(days=6)
        start_iso = week_start.isoformat()
        end_iso = week_end.isoformat()
        return [
            g for g in self.schedule
            if start_iso <= g.get('date_pt', '') <= end_iso
        ]

    def compute_week_lock_datetime(self, week_start: date) -> datetime | None:
        """1 hour before the first scheduled game starting after Friday 8:00 AM PT."""
        games = self._games_in_week(week_start)
        if not games:
            return None

        friday_8am = TU.combine_in_tz(week_start, time(8, 0))
        after_8am = []
        all_starts = []
        for g in games:
            st = TU.to_tz(datetime.fromisoformat(g['start_pt_iso']))
            all_starts.append(st)
            if st >= friday_8am:
                after_8am.append(st)

        first_game = min(after_8am) if after_8am else min(all_starts)
        return first_game - timedelta(hours=1)

    def find_next_active_week_start(self, from_week_start: date) -> date | None:
        """Find the earliest Fri-Thu week >= from_week_start that has >= 1 scheduled PWHL game."""
        if not self.schedule:
            return None

        last_game_date = max(date.fromisoformat(g['date_pt']) for g in self.schedule)
        candidate = from_week_start
        while candidate <= last_game_date:
            if self._games_in_week(candidate):
                return candidate
            logger.info(
                'fantasy_pwhl.find_next_active_week_start(): skipping 0-game break week %s',
                candidate.isoformat(),
            )
            candidate += timedelta(days=7)
        return None

    def _ordered_active_weeks(self) -> list[tuple[str, dict]]:
        items = [
            (wk, rec) for wk, rec in self.weeks.items()
            if rec.get('is_active_week', True)
        ]
        items.sort(key=lambda item: item[0])
        return items

    def get_active_week_key(self) -> str | None:
        active = [wk for wk, rec in self._ordered_active_weeks() if rec.get('status') == 'active']
        return active[-1] if active else None

    def get_pending_week_key(self) -> str | None:
        pending = [wk for wk, rec in self._ordered_active_weeks() if rec.get('status') == 'pending']
        return pending[0] if pending else None

    def get_latest_display_week_key(self) -> str | None:
        active = self.get_active_week_key()
        if active:
            return active
        finalized = [wk for wk, rec in self._ordered_active_weeks() if rec.get('status') == 'finalized']
        return finalized[-1] if finalized else None

    def get_week_key_by_number_or_default(self, week_number: int | None = None) -> str | None:
        if week_number is None:
            return self.get_latest_display_week_key()
        for wk, rec in self._ordered_active_weeks():
            if rec.get('week_number') == week_number:
                return wk
        return None

    def get_consecutive_weeks_used(
        self,
        user_id: str,
        player_id: str,
        before_week_key: str,
    ) -> int:
        """Count consecutive locked (active/finalized) active weeks immediately preceding `before_week_key`."""
        uid = str(user_id)
        pid = str(player_id)
        prior_locked = [
            (wk, rec) for wk, rec in self._ordered_active_weeks()
            if wk < before_week_key and rec.get('status') in ('active', 'finalized')
        ]
        streak = 0
        for _, rec in reversed(prior_locked):
            lineup = rec.get('lineups', {}).get(uid)
            if lineup and pid in lineup_player_ids(lineup):
                streak += 1
            else:
                break
        return streak

    def get_cooldown_players(self, user_id: str, week_key: str) -> set[str]:
        uid = str(user_id)
        prior_locked = [
            (wk, rec) for wk, rec in self._ordered_active_weeks()
            if wk < week_key and rec.get('status') in ('active', 'finalized')
        ]
        if len(prior_locked) < MAX_CONSECUTIVE_WEEKS:
            return set()

        recent = prior_locked[-MAX_CONSECUTIVE_WEEKS:]
        sets = [
            lineup_player_ids(rec.get('lineups', {}).get(uid, empty_lineup()))
            for _, rec in recent
        ]
        if not sets:
            return set()
        return set.intersection(*sets)

    def _build_carryover_lineup(self, user_id: str, target_week_key: str) -> tuple[dict[str, list[str]], list[str]]:
        """Carry over previous locked active week's lineup, clearing any 2-week cooldown players."""
        uid = str(user_id)
        prior_locked = [
            (wk, rec) for wk, rec in self._ordered_active_weeks()
            if wk < target_week_key and rec.get('status') in ('active', 'finalized')
        ]
        if not prior_locked:
            return empty_lineup(), []

        prev_wk, prev_rec = prior_locked[-1]
        prev_lineup = prev_rec.get('lineups', {}).get(uid, empty_lineup())
        cooldown = self.get_cooldown_players(uid, target_week_key)

        new_lineup = empty_lineup()
        cleared: list[str] = []
        for key in ('forwards', 'defense', 'goalie'):
            for pid in prev_lineup.get(key, []):
                if pid in cooldown:
                    cleared.append(pid)
                else:
                    new_lineup[key].append(pid)

        if cleared:
            logger.info(
                'fantasy_pwhl._build_carryover_lineup(): user=%s target_week=%s (from %s) '
                'auto-cleared 2-week cooldown players=%s',
                uid, target_week_key, prev_wk, cleared,
            )
        return new_lineup, cleared

    def _next_week_number(self) -> int:
        nums = [rec.get('week_number', 0) for _, rec in self._ordered_active_weeks()]
        return (max(nums) + 1) if nums else 1

    def ensure_pending_week(self, now: datetime | None = None) -> str | None:
        """Ensure an active upcoming `pending` week exists and its lock timestamp is up to date."""
        existing = self.get_pending_week_key()
        if existing:
            rec = self.weeks[existing]
            week_start = date.fromisoformat(existing)
            lock_dt = self.compute_week_lock_datetime(week_start)
            if lock_dt is not None:
                rec['lock_datetime_iso'] = lock_dt.isoformat()
            # Ensure all registered users have a lineup entry
            for uid in self.users:
                if uid not in rec['lineups']:
                    rec['lineups'][uid], _ = self._build_carryover_lineup(uid, existing)
            if self.pending_week_key != existing or (
                self.players and not any(self.eligible_players_by_pos.values())
            ):
                self.rebuild_eligible_cache()
            else:
                self.pending_week_key = existing
            return existing

        if not self.schedule:
            logger.info('fantasy_pwhl.ensure_pending_week(): schedule cache empty; deferring pending week creation')
            self.pending_week_key = None
            return None

        ref_now = now or TU.now()
        this_fri = get_friday_week_start(ref_now.date())
        active_key = self.get_active_week_key()

        if active_key:
            search_start = date.fromisoformat(active_key) + timedelta(days=7)
        else:
            # Check if this Fri-Thu week still has an unpassed lock; otherwise move to next week
            lock_this = self.compute_week_lock_datetime(this_fri)
            if lock_this is not None and ref_now < lock_this and this_fri.isoformat() not in self.weeks:
                search_start = this_fri
            else:
                search_start = this_fri + timedelta(days=7)

        next_start = self.find_next_active_week_start(search_start)
        if next_start is None:
            logger.info('fantasy_pwhl.ensure_pending_week(): no upcoming active weeks found after %s', search_start)
            self.pending_week_key = None
            return None

        week_key = next_start.isoformat()
        if week_key in self.weeks:
            self.pending_week_key = week_key if self.weeks[week_key].get('status') == 'pending' else None
            return self.pending_week_key

        lock_dt = self.compute_week_lock_datetime(next_start)
        scoring_ver = get_scoring_version_for_date(next_start, self.scoring_versions)

        lineups = {}
        cleared_map = {}
        for uid in self.users:
            lineup, cleared = self._build_carryover_lineup(uid, week_key)
            lineups[uid] = lineup
            if cleared:
                cleared_map[uid] = cleared

        self.weeks[week_key] = {
            'week_number': self._next_week_number(),
            'start_date': week_key,
            'end_date': (next_start + timedelta(days=6)).isoformat(),
            'lock_datetime_iso': lock_dt.isoformat() if lock_dt else None,
            'is_active_week': True,
            'status': 'pending',
            'scoring_version_id': scoring_ver.version_id,
            'lineups': lineups,
            'cleared_on_carryover': cleared_map,
            'games': {},
            'result': None,
        }
        self.pending_week_key = week_key
        self.save_state()
        self.rebuild_eligible_cache()
        logger.info(
            'fantasy_pwhl.ensure_pending_week(): created pending week #%d (%s to %s) lock=%s scoring=%s',
            self.weeks[week_key]['week_number'], week_key, self.weeks[week_key]['end_date'],
            self.weeks[week_key]['lock_datetime_iso'], scoring_ver.version_id,
        )
        return week_key

    def rebuild_eligible_cache(self):
        """Rebuild the in-memory player index for teams with >= 1 game in the pending week."""
        pending_key = self.get_pending_week_key()
        self.pending_week_key = pending_key
        self.eligible_players_by_pos = {'F': [], 'D': [], 'G': []}
        self.eligible_team_ids = set()

        if not pending_key or not self.players:
            return

        week_games = self._games_in_week(date.fromisoformat(pending_key))
        for g in week_games:
            if g.get('home_team_id'):
                self.eligible_team_ids.add(str(g['home_team_id']))
            if g.get('away_team_id'):
                self.eligible_team_ids.add(str(g['away_team_id']))

        for p in self.players.values():
            if self.eligible_team_ids and str(p.get('team_id')) not in self.eligible_team_ids:
                continue
            pos = p.get('position_group', 'F')
            if pos in self.eligible_players_by_pos:
                self.eligible_players_by_pos[pos].append(p)

        for pos in self.eligible_players_by_pos:
            self.eligible_players_by_pos[pos].sort(key=lambda p: (p['name'].lower(), p['team_code']))

        logger.info(
            'fantasy_pwhl.rebuild_eligible_cache(): pending_week=%s eligible_teams=%d '
            'counts={F:%d, D:%d, G:%d}',
            pending_key,
            len(self.eligible_team_ids),
            len(self.eligible_players_by_pos['F']),
            len(self.eligible_players_by_pos['D']),
            len(self.eligible_players_by_pos['G']),
        )

    # -----------------------------------------------------------------------
    # Registration & Lineup Mutations (Unordered Set API)
    # -----------------------------------------------------------------------

    def register_user(self, user_id: int, display_name: str, channel_id: int) -> tuple[bool, str]:
        uid = str(user_id)
        logger.info(
            'fantasy_pwhl.register_user(): attempt user_id=%s name=%r channel_id=%s (bound=%s)',
            uid, display_name, channel_id, self.channel_id,
        )

        if uid in self.users:
            return False, f'You are already registered for Fantasy PWHL in <#{self.channel_id}>.'

        if len(self.users) >= MAX_USERS:
            logger.warning('fantasy_pwhl.register_user(): rejected user_id=%s (league full)', uid)
            return False, f'Fantasy PWHL already has {MAX_USERS} registered players.'

        if self.channel_id is None:
            self.channel_id = channel_id
            logger.info('fantasy_pwhl.register_user(): bound fantasy channel_id=%s', channel_id)
        elif channel_id != self.channel_id:
            logger.warning(
                'fantasy_pwhl.register_user(): rejected user_id=%s wrong channel=%s expected=%s',
                uid, channel_id, self.channel_id,
            )
            return False, f'Please run `/fantasy register` in <#{self.channel_id}> (the channel registered by the first player).'

        self.users[uid] = {'name': display_name}
        pending_key = self.ensure_pending_week()
        if pending_key and uid not in self.weeks[pending_key]['lineups']:
            self.weeks[pending_key]['lineups'][uid] = empty_lineup()

        self.save_state()
        self.start_scheduled_tasks()

        if len(self.users) == 1:
            msg = (
                f'Registered **{display_name}** and bound Fantasy PWHL to this channel! '
                'Have the second player run `/fantasy register` in this same channel to complete setup.'
            )
        else:
            msg = f'Registered **{display_name}**! Both players are now registered for Fantasy PWHL.'

        logger.info('fantasy_pwhl.register_user(): SUCCESS user_id=%s users=%s', uid, list(self.users.keys()))
        return True, msg

    def _validate_mutation_context(self, user_id: int) -> tuple[str | None, str | None]:
        uid = str(user_id)
        if uid not in self.users:
            return None, 'You are not registered yet. Run `/fantasy register` first.'

        pending_key = self.ensure_pending_week()
        if not pending_key:
            return None, 'There is no upcoming PWHL week available to edit right now.'

        week = self.weeks[pending_key]
        lock_iso = week.get('lock_datetime_iso')
        if lock_iso and TU.now() >= TU.to_tz(datetime.fromisoformat(lock_iso)):
            return None, 'Lineups for the upcoming week are already locked!'

        if uid not in week['lineups']:
            week['lineups'][uid] = empty_lineup()

        return pending_key, None

    @staticmethod
    def _matches_player_query(label: str, query: str) -> bool:
        q_raw = query.strip().lower()
        if not q_raw:
            return True
        if q_raw in label.lower():
            return True
        q_norm = HC._normalize_text(query)
        return bool(q_norm) and q_norm in HC._normalize_text(label)

    def resolve_player_id(self, query: str) -> tuple[str | None, str | None]:
        """Resolve a player_id, autocomplete label, or player name to a cached player_id."""
        raw = str(query).strip()
        if raw in self.players:
            return raw, None

        if not self.players:
            return None, 'The PWHL roster cache is currently empty. Please try again in a moment.'

        raw_lower = raw.lower()
        norm = HC._normalize_text(raw)
        if not norm:
            return None, 'Player not found in the current roster cache.'

        label_matches: list[dict] = []
        name_matches: list[dict] = []
        for p in self.players.values():
            pos = p.get('position_group', 'F')
            tcode = p.get('team_code', '')
            label_full = f"{p['name']} ({tcode}) [{pos}]"
            label_short = f"{p['name']} ({tcode})"
            if (
                raw_lower in (label_full.lower(), label_short.lower())
                or norm in (HC._normalize_text(label_full), HC._normalize_text(label_short))
            ):
                label_matches.append(p)
            elif p['name'].strip().lower() == raw_lower or HC._normalize_text(p['name']) == norm:
                name_matches.append(p)

        matches = label_matches or name_matches
        if len(matches) == 1:
            return matches[0]['player_id'], None
        if len(matches) > 1:
            opts = ', '.join(
                f"{p['name']} ({p['team_code']}) [{p.get('position_group', 'F')}]"
                for p in sorted(matches, key=lambda x: (x['name'].lower(), x['team_code']))[:5]
            )
            return None, f'Multiple players matched `{raw}`: {opts}. Please select one from autocomplete.'

        return None, 'Player not found in the current roster cache.'

    def _resolve_lineup_player(
        self,
        lineup: dict[str, list[str]],
        query: str,
    ) -> tuple[str | None, str | None, str | None]:
        """Resolve a player_id, label, or name against players currently in `lineup`."""
        raw = str(query).strip()
        for pos, bucket in POSITION_KEYS.items():
            if raw in lineup.get(bucket, []):
                return raw, pos, bucket

        raw_lower = raw.lower()
        norm = HC._normalize_text(raw)
        if not norm:
            return None, None, None

        matches: list[tuple[str, str, str]] = []
        for pos, bucket in POSITION_KEYS.items():
            for pid in lineup.get(bucket, []):
                p = self.players.get(pid)
                if not p:
                    continue
                tcode = p.get('team_code', '')
                label_full = f"{p['name']} ({tcode}) [{pos}]"
                label_short = f"{p['name']} ({tcode})"
                if (
                    raw_lower in (p['name'].strip().lower(), label_full.lower(), label_short.lower())
                    or norm in (
                        HC._normalize_text(p['name']),
                        HC._normalize_text(label_full),
                        HC._normalize_text(label_short),
                    )
                ):
                    matches.append((pid, pos, bucket))

        if len(matches) == 1:
            return matches[0]
        return None, None, None

    def add_player(self, user_id: int, player_id: str) -> tuple[bool, str]:
        uid = str(user_id)
        pending_key, err = self._validate_mutation_context(user_id)
        if err:
            logger.warning('fantasy_pwhl.add_player(): rejected user=%s pid=%s reason=%s', uid, player_id, err)
            return False, err

        pid, resolve_err = self.resolve_player_id(player_id)
        if not pid:
            logger.warning(
                'fantasy_pwhl.add_player(): unknown player_id=%r user=%s (cache_size=%d)',
                player_id, uid, len(self.players),
            )
            return False, resolve_err or 'Player not found in the current roster cache.'
        player = self.players[pid]

        week = self.weeks[pending_key]
        lineup = week['lineups'][uid]
        before = {k: list(v) for k, v in lineup.items()}

        if pid in lineup_player_ids(lineup):
            return False, f"**{player['name']}** is already in your pending lineup."

        if pid in self.get_cooldown_players(uid, pending_key):
            logger.info('fantasy_pwhl.add_player(): cooldown rejected user=%s pid=%s (%s)', uid, pid, player['name'])
            return False, (
                f"**{player['name']}** is on cooldown for Week {week['week_number']} "
                f'(rostered {MAX_CONSECUTIVE_WEEKS} consecutive weeks).'
            )

        if self.eligible_team_ids and str(player.get('team_id')) not in self.eligible_team_ids:
            logger.info('fantasy_pwhl.add_player(): 0-game player rejected user=%s pid=%s (%s)', uid, pid, player['name'])
            return False, f"**{player['name']}** ({player['team_code']}) has no games scheduled in Week {week['week_number']}."

        pos = player['position_group']
        bucket = POSITION_KEYS[pos]
        limit = POSITION_LIMITS[pos]
        if len(lineup[bucket]) >= limit:
            return False, (
                f'Your **{bucket}** slots are full ({limit}/{limit}). '
                'Use `/fantasy remove-player` or `/fantasy swap-player` first.'
            )

        lineup[bucket].append(pid)
        self.save_state()
        logger.info(
            'fantasy_pwhl.add_player(): user=%s week=%s added pid=%s (%s %s/%s) before=%s after=%s',
            uid, pending_key, pid, player['name'], player['team_code'], pos, before, lineup,
        )
        return True, f"Added **{player['name']}** ({player['team_code']} - {pos}) to your Week {week['week_number']} pending lineup."

    def remove_player(self, user_id: int, player_id: str) -> tuple[bool, str]:
        uid = str(user_id)
        pending_key, err = self._validate_mutation_context(user_id)
        if err:
            logger.warning('fantasy_pwhl.remove_player(): rejected user=%s pid=%s reason=%s', uid, player_id, err)
            return False, err

        week = self.weeks[pending_key]
        lineup = week['lineups'][uid]
        before = {k: list(v) for k, v in lineup.items()}

        pid, _, removed_bucket = self._resolve_lineup_player(lineup, player_id)
        if not removed_bucket or not pid:
            return False, 'That player is not in your pending lineup.'
        lineup[removed_bucket].remove(pid)

        self.save_state()
        pname = self._player_display(pid)
        logger.info(
            'fantasy_pwhl.remove_player(): user=%s week=%s removed pid=%s (%s) before=%s after=%s',
            uid, pending_key, pid, pname, before, lineup,
        )
        return True, f"Removed **{pname}** from your Week {week['week_number']} pending lineup."

    def swap_player(self, user_id: int, remove_pid: str, add_pid: str) -> tuple[bool, str]:
        uid = str(user_id)
        pending_key, err = self._validate_mutation_context(user_id)
        if err:
            logger.warning('fantasy_pwhl.swap_player(): rejected user=%s remove=%s add=%s reason=%s', uid, remove_pid, add_pid, err)
            return False, err

        week = self.weeks[pending_key]
        lineup = week['lineups'][uid]
        before = {k: list(v) for k, v in lineup.items()}

        r_pid, remove_pos, remove_bucket = self._resolve_lineup_player(lineup, remove_pid)
        if not remove_bucket or not r_pid:
            return False, 'The player to remove is not in your pending lineup.'

        a_pid, resolve_err = self.resolve_player_id(add_pid)
        if not a_pid:
            if not self.players:
                return False, resolve_err or 'The PWHL roster cache is currently empty. Please try again in a moment.'
            if resolve_err and resolve_err.startswith('Multiple players matched'):
                return False, resolve_err
            return False, 'Replacement player not found in the current roster cache.'
        add_player = self.players[a_pid]

        if add_player['position_group'] != remove_pos:
            return False, (
                f"Position mismatch: cannot swap a **{remove_pos}** for "
                f"**{add_player['name']}** ({add_player['position_group']})."
            )

        if a_pid in lineup_player_ids(lineup):
            return False, f"**{add_player['name']}** is already in your pending lineup."

        if a_pid in self.get_cooldown_players(uid, pending_key):
            return False, (
                f"**{add_player['name']}** is on cooldown for Week {week['week_number']} "
                f'(rostered {MAX_CONSECUTIVE_WEEKS} consecutive weeks).'
            )

        if self.eligible_team_ids and str(add_player.get('team_id')) not in self.eligible_team_ids:
            return False, f"**{add_player['name']}** ({add_player['team_code']}) has no games scheduled in Week {week['week_number']}."

        lineup[remove_bucket].remove(r_pid)
        lineup[remove_bucket].append(a_pid)
        self.save_state()

        old_name = self._player_display(r_pid)
        new_name = self._player_display(a_pid)
        logger.info(
            'fantasy_pwhl.swap_player(): user=%s week=%s swapped %s (%s) -> %s (%s) before=%s after=%s',
            uid, pending_key, r_pid, old_name, a_pid, new_name, before, lineup,
        )
        return True, f"Swapped **{old_name}** → **{new_name}** in your Week {week['week_number']} pending lineup."

    # -----------------------------------------------------------------------
    # Autocomplete Helpers (In-Memory, Fast)
    # -----------------------------------------------------------------------

    def _ensure_eligible_cache_ready(self, pending_key: str):
        if self.players and (
            self.pending_week_key != pending_key
            or not any(self.eligible_players_by_pos.values())
        ):
            self.rebuild_eligible_cache()

    def get_add_autocomplete_candidates(self, user_id: int, query: str = '') -> list[dict]:
        uid = str(user_id)
        pending_key = self.get_pending_week_key()
        if not pending_key or uid not in self.users:
            return []
        self._ensure_eligible_cache_ready(pending_key)

        lineup = self.weeks[pending_key]['lineups'].get(uid, empty_lineup())
        existing = lineup_player_ids(lineup)
        cooldown = self.get_cooldown_players(uid, pending_key)

        candidates = []
        for pos, limit in POSITION_LIMITS.items():
            bucket = POSITION_KEYS[pos]
            if len(lineup.get(bucket, [])) >= limit:
                continue
            for p in self.eligible_players_by_pos.get(pos, []):
                pid = p['player_id']
                if pid in existing or pid in cooldown:
                    continue
                label = f"{p['name']} ({p['team_code']}) [{pos}]"
                if self._matches_player_query(label, query):
                    candidates.append(p)

        candidates.sort(key=lambda p: (p['name'].lower(), p['team_code']))
        return candidates[:AUTOCOMPLETE_LIMIT]

    def get_remove_autocomplete_candidates(self, user_id: int, query: str = '') -> list[dict]:
        uid = str(user_id)
        pending_key = self.get_pending_week_key()
        if not pending_key or uid not in self.users:
            return []

        lineup = self.weeks[pending_key]['lineups'].get(uid, empty_lineup())
        results = []
        for pos, bucket in POSITION_KEYS.items():
            for pid in lineup.get(bucket, []):
                p = self.players.get(pid, {'player_id': pid, 'name': f'Player {pid}', 'team_code': '???', 'position_group': pos})
                label = f"{p['name']} ({p['team_code']}) [{pos}]"
                if self._matches_player_query(label, query):
                    results.append(p)
        results.sort(key=lambda p: (p['position_group'], p['name'].lower()))
        return results[:AUTOCOMPLETE_LIMIT]

    def get_swap_add_autocomplete_candidates(
        self,
        user_id: int,
        remove_pid: str | None,
        query: str = '',
    ) -> list[dict]:
        uid = str(user_id)
        pending_key = self.get_pending_week_key()
        if not pending_key or uid not in self.users:
            return []
        self._ensure_eligible_cache_ready(pending_key)

        lineup = self.weeks[pending_key]['lineups'].get(uid, empty_lineup())
        target_pos = None
        if remove_pid:
            _, target_pos, _ = self._resolve_lineup_player(lineup, remove_pid)

        if target_pos is None:
            return self.get_add_autocomplete_candidates(user_id, query=query)

        existing = lineup_player_ids(lineup)
        cooldown = self.get_cooldown_players(uid, pending_key)

        candidates = []
        for p in self.eligible_players_by_pos.get(target_pos, []):
            pid = p['player_id']
            if pid in existing or pid in cooldown:
                continue
            label = f"{p['name']} ({p['team_code']}) [{target_pos}]"
            if self._matches_player_query(label, query):
                candidates.append(p)
        candidates.sort(key=lambda p: (p['name'].lower(), p['team_code']))
        return candidates[:AUTOCOMPLETE_LIMIT]

    def get_all_player_autocomplete_candidates(self, query: str = '') -> list[dict]:
        results = []
        for p in self.players.values():
            label = f"{p['name']} ({p['team_code']}) [{p['position_group']}]"
            if self._matches_player_query(label, query):
                results.append(p)
        results.sort(key=lambda p: (p['name'].lower(), p['team_code']))
        return results[:AUTOCOMPLETE_LIMIT]

    # -----------------------------------------------------------------------
    # Scoring, Tiebreaker & Stat Corrections
    # -----------------------------------------------------------------------

    def _score_game_for_week(self, week: dict, game_meta: dict, summary: dict) -> dict:
        ver_id = week.get('scoring_version_id', 'v1')
        ver = get_scoring_version_by_id(ver_id, self.scoring_versions) or self.scoring_versions[-1]

        player_stats = {}
        player_scores = {}
        player_breakdowns = {}
        player_names = {}

        for pid, st in summary.get('skaters', {}).items():
            sc, bd = ver.score_skater_fn(st)
            player_stats[pid] = st
            player_scores[pid] = sc
            player_breakdowns[pid] = bd
            player_names[pid] = st.get('name', f'Player {pid}')

        for pid, st in summary.get('goalies', {}).items():
            sc, bd = ver.score_goalie_fn(st)
            player_stats[pid] = st
            player_scores[pid] = sc
            player_breakdowns[pid] = bd
            player_names[pid] = st.get('name', f'Player {pid}')

        rostered_pids = set()
        for lu in week.get('lineups', {}).values():
            rostered_pids |= lineup_player_ids(lu)

        for pid in sorted(rostered_pids):
            if pid in player_scores:
                logger.info(
                    'fantasy_pwhl._score_game_for_week(): week=%s game_id=%s scoring=%s '
                    'rostered_player pid=%s (%s) score=%s (%s) raw=%s',
                    week['start_date'], game_meta['game_id'], ver.version_id,
                    pid, player_names.get(pid), player_scores[pid],
                    player_breakdowns.get(pid), player_stats.get(pid),
                )

        return {
            'game_id': str(game_meta['game_id']),
            'date_pt': game_meta['date_pt'],
            'start_pt_iso': game_meta['start_pt_iso'],
            'away_team_id': game_meta.get('away_team_id', ''),
            'away_code': game_meta.get('away_code', ''),
            'home_team_id': game_meta.get('home_team_id', ''),
            'home_code': game_meta.get('home_code', ''),
            'is_final': bool(game_meta.get('is_final', False)),
            'last_fetched_iso': TU.now().isoformat(),
            'player_stats': player_stats,
            'player_scores': player_scores,
            'player_breakdowns': player_breakdowns,
        }

    def get_player_week_games(self, week: dict, player_id: str) -> tuple[list[dict], list[dict], float]:
        """Return `(played_games, upcoming_games, best_score)` for `player_id` in `week`."""
        pid = str(player_id)
        played = []
        for gid, grec in sorted(week.get('games', {}).items(), key=lambda item: item[1].get('start_pt_iso', '')):
            if pid in grec.get('player_scores', {}):
                played.append({
                    'game_id': gid,
                    'date_pt': grec['date_pt'],
                    'start_pt_iso': grec.get('start_pt_iso', ''),
                    'away_code': grec.get('away_code', ''),
                    'home_code': grec.get('home_code', ''),
                    'score': float(grec['player_scores'][pid]),
                    'breakdown': grec.get('player_breakdowns', {}).get(pid, ''),
                    'stats': grec.get('player_stats', {}).get(pid, {}),
                })

        played_ids = {g['game_id'] for g in played}
        player = self.players.get(pid)
        upcoming = []
        if player:
            tid = str(player.get('team_id', ''))
            week_start = date.fromisoformat(week['start_date'])
            for g in self._games_in_week(week_start):
                if str(g['game_id']) in played_ids:
                    continue
                if g.get('is_final'):
                    continue
                if str(g.get('home_team_id')) == tid or str(g.get('away_team_id')) == tid:
                    upcoming.append(g)

        best_score = round(max((g['score'] for g in played), default=0.0), 2)
        return played, upcoming, best_score

    def compute_week_result(self, week: dict) -> dict:
        totals: dict[str, float] = {}
        sorted_slot_scores: dict[str, list[float]] = {}
        player_best_scores: dict[str, dict[str, float]] = {}

        for uid in sorted(self.users.keys()):
            lineup = week.get('lineups', {}).get(uid, empty_lineup())
            pids = (
                list(lineup.get('forwards', []))
                + list(lineup.get('defense', []))
                + list(lineup.get('goalie', []))
            )
            slot_scores = []
            p_map = {}
            for pid in pids:
                _, _, best = self.get_player_week_games(week, pid)
                slot_scores.append(best)
                p_map[pid] = best

            while len(slot_scores) < TOTAL_LINEUP_SLOTS:
                slot_scores.append(0.0)

            totals[uid] = round(sum(slot_scores), 2)
            sorted_slot_scores[uid] = sorted(slot_scores, reverse=True)
            player_best_scores[uid] = p_map

        winner_user_id = None
        is_tie = False
        tiebreaker_used = False
        user_ids = sorted(self.users.keys())
        if len(user_ids) == 2:
            u1, u2 = user_ids
            k1 = (totals[u1], sorted_slot_scores[u1])
            k2 = (totals[u2], sorted_slot_scores[u2])
            if k1 > k2:
                winner_user_id = u1
                tiebreaker_used = totals[u1] == totals[u2]
            elif k2 > k1:
                winner_user_id = u2
                tiebreaker_used = totals[u1] == totals[u2]
            else:
                is_tie = True

        return {
            'totals': totals,
            'sorted_slot_scores': sorted_slot_scores,
            'player_best_scores': player_best_scores,
            'winner_user_id': winner_user_id,
            'is_tie': is_tie,
            'tiebreaker_used': tiebreaker_used,
        }

    def sync_completed_games_sync(self, week_keys: list[str] | None = None) -> list[dict]:
        """Fetch/update boxscores for completed games in active + most recent finalized week.

        Returns a list of stat-correction notices for any finalized week where a rostered
        player's stats or score changed.
        """
        if week_keys is None:
            week_keys = []
            active_k = self.get_active_week_key()
            if active_k:
                week_keys.append(active_k)
            finalized = [wk for wk, rec in self._ordered_active_weeks() if rec.get('status') == 'finalized']
            if finalized:
                week_keys.append(finalized[-1])

        correction_notices = []
        changed_any = False

        for wk in week_keys:
            week = self.weeks.get(wk)
            if not week:
                continue

            is_finalized_week = week.get('status') == 'finalized'
            week_start = date.fromisoformat(wk)
            sched_games = self._games_in_week(week_start)
            final_games = [g for g in sched_games if g.get('is_final')]

            rostered_pids = set()
            for lu in week.get('lineups', {}).values():
                rostered_pids |= lineup_player_ids(lu)

            week_diffs = []
            for g in final_games:
                gid = str(g['game_id'])
                old_rec = week.get('games', {}).get(gid)
                try:
                    summary = self.api.fetch_game_summary(gid)
                except Exception:
                    logger.exception('fantasy_pwhl.sync_completed_games_sync(): failed game_id=%s', gid)
                    continue

                new_rec = self._score_game_for_week(week, g, summary)

                if old_rec is not None:
                    old_scores = old_rec.get('player_scores', {})
                    old_stats = old_rec.get('player_stats', {})
                    new_scores = new_rec.get('player_scores', {})
                    new_stats = new_rec.get('player_stats', {})

                    for pid in sorted(rostered_pids):
                        if (
                            old_scores.get(pid) != new_scores.get(pid)
                            or old_stats.get(pid) != new_stats.get(pid)
                        ):
                            diff = {
                                'game_id': gid,
                                'matchup': f"{g.get('away_code')} @ {g.get('home_code')}",
                                'date_pt': g.get('date_pt'),
                                'player_id': pid,
                                'player_name': self._player_display(pid),
                                'old_score': old_scores.get(pid, 0.0),
                                'new_score': new_scores.get(pid, 0.0),
                                'old_breakdown': old_rec.get('player_breakdowns', {}).get(pid, 'DNP'),
                                'new_breakdown': new_rec.get('player_breakdowns', {}).get(pid, 'DNP'),
                            }
                            week_diffs.append(diff)
                            logger.warning(
                                'fantasy_pwhl.sync_completed_games_sync(): STAT CORRECTION week=%s diff=%s',
                                wk, diff,
                            )

                week.setdefault('games', {})[gid] = new_rec
                changed_any = True

            if is_finalized_week and week_diffs:
                old_result = week.get('result')
                new_result = self.compute_week_result(week)
                week['result'] = new_result
                correction_notices.append({
                    'week_key': wk,
                    'week_number': week['week_number'],
                    'diffs': week_diffs,
                    'old_result': old_result,
                    'new_result': new_result,
                })

        if changed_any:
            self.save_state()

        return correction_notices

    # -----------------------------------------------------------------------
    # Formatting Views
    # -----------------------------------------------------------------------

    def _player_display(self, player_id: str) -> str:
        p = self.players.get(str(player_id))
        if p:
            return f"{p['name']} ({p['team_code']})"
        return f'Player {player_id}'

    def _user_name(self, user_id: str) -> str:
        return self.users.get(str(user_id), {}).get('name', f'<@{user_id}>')

    def format_lineup_message(self, user_id: int | str, week_key: str | None = None) -> str:
        uid = str(user_id)
        wk = week_key or self.get_latest_display_week_key()
        if not wk or wk not in self.weeks:
            return 'No active or completed fantasy week found yet.'

        week = self.weeks[wk]
        lineup = week.get('lineups', {}).get(uid, empty_lineup())
        res = self.compute_week_result(week)
        total = res['totals'].get(uid, 0.0)

        lines = [
            f"**{self._user_name(uid)} — Week {week['week_number']} Lineup** "
            f"({week['start_date']} to {week['end_date']}, `{week['status']}`, scoring `{week['scoring_version_id']}`)"
        ]

        for pos_label, bucket, limit in (('Forwards', 'forwards', 3), ('Defense', 'defense', 2), ('Goalie', 'goalie', 1)):
            lines.append(f'**{pos_label}:**')
            pids = sorted(lineup.get(bucket, []), key=lambda p: self._player_display(p).lower())
            for pid in pids:
                played, upcoming, best = self.get_player_week_games(week, pid)
                game_parts = []
                for g in played:
                    game_parts.append(f"{g['date_pt']}: **{format_pts(g['score'])} pts** ({g['breakdown']})")
                for g in upcoming:
                    tid = self.players.get(pid, {}).get('team_id', '')
                    game_parts.append(_format_schedule_entry(g, tid))
                games_str = '; '.join(game_parts) if game_parts else 'No games scheduled'
                lines.append(f"- **{self._player_display(pid)}** → Best: **{format_pts(best)} pts** | {games_str}")
            for _ in range(limit - len(pids)):
                lines.append('- *(empty slot)* → **0 pts**')

        lines.append(f'\n**Total Score:** **{format_pts(total)} pts**')
        return '\n'.join(lines)

    def format_pending_message(self, user_id: int | str) -> str:
        uid = str(user_id)
        pending_key = self.ensure_pending_week()
        if not pending_key:
            return 'There is no upcoming PWHL week scheduled.'

        week = self.weeks[pending_key]
        lineup = week.get('lineups', {}).get(uid, empty_lineup())
        week_start = date.fromisoformat(pending_key)
        week_games = self._games_in_week(week_start)

        lock_str = 'TBD'
        if week.get('lock_datetime_iso'):
            lock_pt = TU.to_tz(datetime.fromisoformat(week['lock_datetime_iso']))
            lock_str = lock_pt.strftime('%a %b %d at %I:%M %p').replace(' 0', ' ') + ' PT'

        lines = [
            f"**{self._user_name(uid)} — Pending Lineup for Week {week['week_number']}** "
            f"({week['start_date']} to {week['end_date']})",
            f'Lock time: **{lock_str}**',
        ]
        if self.player_cache_meta.get('used_preseason_fallback'):
            lines.append('_Note: Currently using pre-season rosters until regular-season rosters are published._')

        for pos_label, bucket, limit in (('Forwards', 'forwards', 3), ('Defense', 'defense', 2), ('Goalie', 'goalie', 1)):
            lines.append(f'**{pos_label}:**')
            pids = sorted(lineup.get(bucket, []), key=lambda p: self._player_display(p).lower())
            for pid in pids:
                streak = self.get_consecutive_weeks_used(uid, pid, pending_key)
                streak_tag = f'{streak + 1}/{MAX_CONSECUTIVE_WEEKS} wks'
                if streak + 1 >= MAX_CONSECUTIVE_WEEKS:
                    streak_tag += ' (cooldown after this week)'

                tid = str(self.players.get(pid, {}).get('team_id', ''))
                p_games = [
                    g for g in week_games
                    if str(g.get('home_team_id')) == tid or str(g.get('away_team_id')) == tid
                ]
                if p_games:
                    sched_str = '; '.join(_format_schedule_entry(g, tid) for g in p_games)
                else:
                    sched_str = '⚠️ No games next week'
                lines.append(f"- **{self._player_display(pid)}** [{streak_tag}] — {sched_str}")
            for _ in range(limit - len(pids)):
                lines.append('- *(empty slot)*')

        cleared = week.get('cleared_on_carryover', {}).get(uid, [])
        if cleared:
            cleared_names = ', '.join(self._player_display(pid) for pid in cleared)
            lines.append(f'\n_Auto-cleared due to {MAX_CONSECUTIVE_WEEKS}-week limit:_ {cleared_names}')

        return '\n'.join(lines)

    def format_matchup_message(self, week_key: str | None = None) -> str:
        wk = week_key or self.get_latest_display_week_key()
        if not wk or wk not in self.weeks:
            return 'No active or completed fantasy matchup found yet.'

        week = self.weeks[wk]
        res = self.compute_week_result(week)
        status = week.get('status', 'active')

        lines = [
            f"**Fantasy PWHL — Week {week['week_number']} Matchup** "
            f"({week['start_date']} to {week['end_date']}, `{status}`)"
        ]

        for uid in sorted(self.users.keys()):
            lineup = week.get('lineups', {}).get(uid, empty_lineup())
            total = res['totals'].get(uid, 0.0)
            lines.append(f"\n**{self._user_name(uid)} — {format_pts(total)} pts**")
            for pos, bucket in POSITION_KEYS.items():
                pids = sorted(lineup.get(bucket, []), key=lambda p: self._player_display(p).lower())
                for pid in pids:
                    played, upcoming, best = self.get_player_week_games(week, pid)
                    if played:
                        scores_str = ', '.join(f"{format_pts(g['score'])}" for g in played)
                        detail = f'games: [{scores_str}]'
                    else:
                        detail = 'no games played'
                    if upcoming:
                        detail += f' ({len(upcoming)} left)'
                    lines.append(f"- [{pos}] **{self._player_display(pid)}**: **{format_pts(best)}** ({detail})")
                for _ in range(POSITION_LIMITS[pos] - len(pids)):
                    lines.append(f'- [{pos}] *(empty)*: **0**')

        user_ids = sorted(self.users.keys())
        if len(user_ids) == 2:
            u1, u2 = user_ids
            verb = 'Won' if status == 'finalized' else 'Leading'
            if res['is_tie']:
                lines.append('\n**Result:** Tied!' if status == 'finalized' else '\n**Status:** Currently Tied!')
            else:
                winner = res['winner_user_id']
                loser = u2 if winner == u1 else u1
                diff = round(res['totals'][winner] - res['totals'][loser], 2)
                if res['tiebreaker_used']:
                    lines.append(f"\n**{verb}:** **{self._user_name(winner)}** (via top individual scorer tiebreaker)")
                else:
                    lines.append(f"\n**{verb}:** **{self._user_name(winner)}** by **{format_pts(diff)} pts**")

        return '\n'.join(lines)

    def format_leaders_message(
        self,
        week_key: str | None = None,
        position: str | None = None,
        page: int = 1,
    ) -> str:
        wk = week_key or self.get_latest_display_week_key()
        if not wk or wk not in self.weeks:
            return 'No active or completed fantasy week found yet.'

        week = self.weeks[wk]
        best_by_player: dict[str, dict] = {}
        for grec in week.get('games', {}).values():
            for pid, score in grec.get('player_scores', {}).items():
                st = grec.get('player_stats', {}).get(pid, {})
                pos = st.get('position_group') or self.players.get(pid, {}).get('position_group', 'F')
                if position and pos != position:
                    continue
                name = st.get('name') or self.players.get(pid, {}).get('name', f'Player {pid}')
                team_code = st.get('team_code') or self.players.get(pid, {}).get('team_code', '???')
                bd = grec.get('player_breakdowns', {}).get(pid, '')
                existing = best_by_player.get(pid)
                if existing is None or float(score) > existing['score']:
                    best_by_player[pid] = {
                        'player_id': pid,
                        'name': name,
                        'team_code': team_code,
                        'position': pos,
                        'score': float(score),
                        'breakdown': bd,
                    }

        ranked = sorted(
            best_by_player.values(),
            key=lambda x: (-x['score'], x['name'].lower()),
        )

        pos_label = position if position else 'All'
        if not ranked:
            return f"**Week {week['week_number']} Leaders ({pos_label})**\nNo completed games scored yet."

        total_pages = max(1, (len(ranked) + LEADERS_PAGE_SIZE - 1) // LEADERS_PAGE_SIZE)
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * LEADERS_PAGE_SIZE
        page_items = ranked[start_idx:start_idx + LEADERS_PAGE_SIZE]

        lines = [
            f"**Week {week['week_number']} Player Scores ({pos_label}) — Page {page}/{total_pages}**"
        ]
        for idx, item in enumerate(page_items, start=start_idx + 1):
            lines.append(
                f"{idx}. **{item['name']}** ({item['team_code']} - {item['position']}) — "
                f"**{format_pts(item['score'])} pts** ({item['breakdown']})"
            )
        return '\n'.join(lines)

    def format_player_lookup_message(self, user_id: int | str, player_id: str, week_key: str | None = None) -> str:
        uid = str(user_id)
        pid, resolve_err = self.resolve_player_id(player_id)
        if not pid:
            return resolve_err or 'Player not found in the current roster cache.'
        player = self.players[pid]

        pending_key = self.ensure_pending_week()
        lines = [f"**{player['name']}** ({player['team_code']} — {player['position_detail'] or player['position_group']})"]

        # Cooldown & pending schedule
        if pending_key:
            p_week = self.weeks[pending_key]
            streak = self.get_consecutive_weeks_used(uid, pid, pending_key) if uid in self.users else 0
            if streak >= MAX_CONSECUTIVE_WEEKS:
                cd_str = f'On cooldown for Week {p_week["week_number"]} ({streak}/{MAX_CONSECUTIVE_WEEKS} weeks used)'
            elif streak > 0:
                cd_str = f'Available ({streak}/{MAX_CONSECUTIVE_WEEKS} consecutive weeks used)'
            else:
                cd_str = 'Available'
            lines.append(f'**Your Status:** {cd_str}')

            week_games = self._games_in_week(date.fromisoformat(pending_key))
            tid = str(player.get('team_id', ''))
            p_games = [
                g for g in week_games
                if str(g.get('home_team_id')) == tid or str(g.get('away_team_id')) == tid
            ]
            lines.append(f"**Week {p_week['week_number']} Schedule ({p_week['start_date']} – {p_week['end_date']}):**")
            if p_games:
                for g in p_games:
                    lines.append(f"- {_format_schedule_entry(g, tid)}")
            else:
                lines.append('- ⚠️ No games scheduled in this week')

        # Recent/selected week fantasy scores & breakdowns
        target_weeks = []
        if week_key and week_key in self.weeks:
            target_weeks = [(week_key, self.weeks[week_key])]
        else:
            scored_weeks = [
                (wk, rec) for wk, rec in self._ordered_active_weeks()
                if rec.get('status') in ('active', 'finalized')
            ]
            target_weeks = scored_weeks[-3:]

        if target_weeks:
            lines.append('**Recent Fantasy Scores:**')
            for _, wrec in reversed(target_weeks):
                played, _, best = self.get_player_week_games(wrec, pid)
                if played:
                    details = '; '.join(
                        f"{g['date_pt']} {g['away_code']}@{g['home_code']}: **{format_pts(g['score'])}** ({g['breakdown']})"
                        for g in played
                    )
                    lines.append(f"- Week {wrec['week_number']}: Best **{format_pts(best)} pts** ({details})")
                else:
                    lines.append(f"- Week {wrec['week_number']}: 0 pts (no games played)")

        return '\n'.join(lines)

    def format_standings_message(self) -> str:
        if not self.users:
            return 'No users registered for Fantasy PWHL yet.'

        finalized = [
            (wk, rec) for wk, rec in self._ordered_active_weeks()
            if rec.get('status') == 'finalized' and rec.get('result')
        ]

        records = {uid: {'W': 0, 'L': 0, 'T': 0, 'pts': 0.0, 'best': 0.0, 'streak': 0} for uid in self.users}
        week_logs = []

        for _, rec in finalized:
            res = rec['result']
            winner = res.get('winner_user_id')
            is_tie = res.get('is_tie', False)

            for uid in self.users:
                pts = float(res.get('totals', {}).get(uid, 0.0))
                records[uid]['pts'] = round(records[uid]['pts'] + pts, 2)
                if pts > records[uid]['best']:
                    records[uid]['best'] = pts

                if is_tie:
                    records[uid]['T'] += 1
                    records[uid]['streak'] = 0
                elif winner == uid:
                    records[uid]['W'] += 1
                    records[uid]['streak'] += 1
                elif winner is not None:
                    records[uid]['L'] += 1
                    records[uid]['streak'] = 0

            user_ids = sorted(self.users.keys())
            if len(user_ids) == 2:
                u1, u2 = user_ids
                t1 = format_pts(res['totals'].get(u1, 0.0))
                t2 = format_pts(res['totals'].get(u2, 0.0))
                if is_tie:
                    outcome = 'Tie'
                else:
                    outcome = f"{self._user_name(winner)} won" + (' (TB)' if res.get('tiebreaker_used') else '')
                week_logs.append(
                    f"- Week {rec['week_number']}: {self._user_name(u1)} **{t1}** vs {self._user_name(u2)} **{t2}** — {outcome}"
                )

        lines = ['**Fantasy PWHL — Season Standings**']
        ranked_users = sorted(
            self.users.keys(),
            key=lambda u: (-records[u]['W'], -records[u]['pts'], self._user_name(u).lower()),
        )
        for uid in ranked_users:
            r = records[uid]
            lines.append(
                f"- **{self._user_name(uid)}**: **{r['W']}-{r['L']}-{r['T']}** | "
                f"Total: **{format_pts(r['pts'])} pts** | Best Week: **{format_pts(r['best'])}** | "
                f"Win Streak: {r['streak']}"
            )

        if week_logs:
            lines.append('\n**Week-by-Week History:**')
            lines.extend(week_logs[-10:])
        else:
            lines.append('\n_No finalized weeks yet._')

        return '\n'.join(lines)

    def format_pending_schedule_message(self, team_key: str | None = None) -> str:
        pending_key = self.ensure_pending_week()
        if not pending_key:
            return 'There is no upcoming PWHL week scheduled.'

        week = self.weeks[pending_key]
        week_start = date.fromisoformat(pending_key)
        week_games = self._games_in_week(week_start)

        lock_str = 'TBD'
        if week.get('lock_datetime_iso'):
            lock_pt = TU.to_tz(datetime.fromisoformat(week['lock_datetime_iso']))
            lock_str = lock_pt.strftime('%a %b %d at %I:%M %p').replace(' 0', ' ') + ' PT'

        def _game_team_keys(g: dict) -> tuple[str | None, str | None]:
            away_t = next(iter(HC._extract_pwhl_teams(g.get('away_name') or g.get('away_code', ''))), None)
            home_t = next(iter(HC._extract_pwhl_teams(g.get('home_name') or g.get('home_code', ''))), None)
            return away_t, home_t

        if team_key is not None:
            if team_key not in HC.PWHL_TEAM_DISPLAY_NAMES:
                return f'Unknown PWHL team `{team_key}`.'
            team_name = HC.PWHL_TEAM_DISPLAY_NAMES[team_key]
            team_games = []
            for g in week_games:
                away_k, home_k = _game_team_keys(g)
                if team_key in (away_k, home_k):
                    team_games.append((g, team_key == home_k))

            lines = [
                f"**Fantasy PWHL — {team_name} Week {week['week_number']} Schedule** "
                f"({week['start_date']} to {week['end_date']})",
                f'Roster lock: **{lock_str}**',
            ]
            if not team_games:
                lines.append(f"\n⚠️ **{team_name}** has **0 games** scheduled in Week {week['week_number']}.")
                return '\n'.join(lines)

            lines.append(f"**{len(team_games)} game{'s' if len(team_games) != 1 else ''} scheduled:**")
            for g, is_home in team_games:
                start_pt = TU.to_tz(datetime.fromisoformat(g['start_pt_iso']))
                day_str = start_pt.strftime('%a, %b %d').replace(' 0', ' ')
                time_str = start_pt.strftime('%I:%M %p').lstrip('0') + ' PT'
                opp = f"vs {g.get('away_name') or g.get('away_code')}" if is_home else f"@ {g.get('home_name') or g.get('home_code')}"
                venue_note = _format_game_venue_note(g.get('away_name', ''), g.get('home_name', ''), g.get('venue_name', ''))
                lines.append(f'- **{day_str}:** {opp}{venue_note} at {time_str}')
            return '\n'.join(lines)

        # Overall league pending week schedule
        lines = [
            f"**Fantasy PWHL — Week {week['week_number']} Schedule** "
            f"({week['start_date']} to {week['end_date']})",
            f'Roster lock: **{lock_str}**',
        ]
        if not week_games:
            lines.append('\nNo games scheduled in this week.')
            return '\n'.join(lines)

        team_counts = {tk: 0 for tk in HC.PWHL_TEAM_DISPLAY_NAMES}
        team_codes = {tk: HC.PWHL_TEAMS[tk][0].upper() for tk in HC.PWHL_TEAM_DISPLAY_NAMES}

        current_day = None
        for g in week_games:
            start_pt = TU.to_tz(datetime.fromisoformat(g['start_pt_iso']))
            g_day = start_pt.date()
            if g_day != current_day:
                current_day = g_day
                day_label = start_pt.strftime('%A, %b %d').replace(' 0', ' ')
                lines.append(f'\n**{day_label}**')
            time_str = start_pt.strftime('%I:%M %p').lstrip('0') + ' PT'
            away_disp = g.get('away_name') or g.get('away_code')
            home_disp = g.get('home_name') or g.get('home_code')
            venue_note = _format_game_venue_note(g.get('away_name', ''), g.get('home_name', ''), g.get('venue_name', ''))
            lines.append(f'- **{away_disp} @ {home_disp}**{venue_note} at {time_str}')

            away_k, home_k = _game_team_keys(g)
            if away_k in team_counts:
                team_counts[away_k] += 1
                if g.get('away_code'):
                    team_codes[away_k] = g['away_code']
            if home_k in team_counts:
                team_counts[home_k] += 1
                if g.get('home_code'):
                    team_codes[home_k] = g['home_code']

        by_count: dict[int, list[str]] = {}
        for tk, cnt in team_counts.items():
            by_count.setdefault(cnt, []).append(team_codes[tk])

        lines.append('\n**Games This Week by Team:**')
        for cnt in sorted(by_count.keys(), reverse=True):
            codes_str = ', '.join(sorted(by_count[cnt]))
            label = f'{cnt} game' if cnt == 1 else f'{cnt} games'
            lines.append(f'- **{label}:** {codes_str}')

        return '\n'.join(lines)

    def format_team_roster_message(self, team_key: str, user_id: int | str | None = None) -> str:
        if team_key not in HC.PWHL_TEAM_DISPLAY_NAMES:
            return f'Unknown PWHL team `{team_key}`.'

        team_name = HC.PWHL_TEAM_DISPLAY_NAMES[team_key]
        team_players = [
            p for p in self.players.values()
            if team_key in HC._extract_pwhl_teams(p.get('team_code', ''))
        ]
        if not team_players:
            return f'**{team_name} Roster**\nNo players found in the current roster cache.'

        pending_key = self.get_pending_week_key()
        uid = str(user_id) if user_id is not None else None
        in_pending: set[str] = set()
        cooldown: set[str] = set()
        if uid and uid in self.users and pending_key:
            in_pending = lineup_player_ids(self.weeks[pending_key]['lineups'].get(uid, empty_lineup()))
            cooldown = self.get_cooldown_players(uid, pending_key)

        by_pos = {'F': [], 'D': [], 'G': []}
        for p in team_players:
            pos = p.get('position_group', 'F')
            by_pos.setdefault(pos, []).append(p)

        lines = [f'**{team_name} Roster ({len(team_players)} players)**']
        if self.player_cache_meta.get('used_preseason_fallback'):
            lines.append('_Note: Currently showing pre-season rosters until regular-season rosters are published._')

        for label, pos_key in (('Forwards', 'F'), ('Defense', 'D'), ('Goalies', 'G')):
            group = sorted(by_pos.get(pos_key, []), key=lambda p: p['name'].lower())
            lines.append(f'\n**{label} ({len(group)}):**')
            if not group:
                lines.append('- *(none)*')
                continue
            for p in group:
                pid = p['player_id']
                jersey = f"#{p['jersey_number']} " if p.get('jersey_number') else ''
                pos_detail = p.get('position_detail') or pos_key
                tags = []
                if pid in in_pending:
                    tags.append('in pending')
                if pid in cooldown:
                    tags.append('cooldown')
                tag_str = f" _[{', '.join(tags)}]_" if tags else ''
                lines.append(f"- {jersey}**{p['name']}** ({pos_detail}){tag_str}")

        return '\n'.join(lines)

    def format_cache_status_message(self, header: str = 'Fantasy PWHL — Cache Status') -> str:
        meta = self.player_cache_meta or {}
        season_id = meta.get('season_id') or 'unknown'
        roster_season_id = meta.get('roster_season_id') or season_id
        season_str = f'`{season_id}`'
        if meta.get('used_preseason_fallback'):
            season_str += f' (pre-season roster fallback: `{roster_season_id}`)'

        pending_key = self.get_pending_week_key()
        if pending_key and pending_key in self.weeks:
            pw = self.weeks[pending_key]
            pending_str = f"Week {pw['week_number']} ({pw['start_date']} to {pw['end_date']})"
        else:
            pending_str = 'None'

        total_counts = {'F': 0, 'D': 0, 'G': 0}
        team_counts: dict[str, dict[str, int]] = {}
        for p in self.players.values():
            tcode = (p.get('team_code') or f"Team {p.get('team_id', '?')}").strip()
            pos = p.get('position_group', 'F')
            if pos not in ('F', 'D', 'G'):
                pos = 'F'
            total_counts[pos] += 1
            bucket = team_counts.setdefault(tcode, {'F': 0, 'D': 0, 'G': 0})
            bucket[pos] += 1

        total_players = len(self.players)
        lines = [
            f'**{header}**',
            f"Season: {season_str} | Schedule: **{len(self.schedule)}** games | Pending: **{pending_str}**",
            (
                f"Cached Players: **{total_players}** across **{len(team_counts)}** teams "
                f"({total_counts['F']} F, {total_counts['D']} D, {total_counts['G']} G)"
            ),
        ]

        failed_teams = meta.get('failed_teams') or []
        if failed_teams:
            lines.append(f"⚠️ Failed team fetches (kept prior cache if available): `{', '.join(map(str, failed_teams))}`")

        if not team_counts:
            lines.append('_No players currently cached._')
            return '\n'.join(lines)

        team_col_w = max(4, max(len(t) for t in team_counts))
        table_lines = [
            f"{'Team':<{team_col_w}} |  F |  D |  G | Total",
            f"{'-' * team_col_w}-+----+----+----+------",
        ]
        for tcode in sorted(team_counts.keys()):
            c = team_counts[tcode]
            t_tot = c['F'] + c['D'] + c['G']
            table_lines.append(
                f"{tcode:<{team_col_w}} | {c['F']:>2} | {c['D']:>2} | {c['G']:>2} | {t_tot:>5}"
            )
        lines.append('```\n' + '\n'.join(table_lines) + '\n```')
        return '\n'.join(lines)

    def format_rules_message(self, version_id: str | None = None) -> str:
        if version_id:
            ver = get_scoring_version_by_id(version_id, self.scoring_versions)
            if not ver:
                return f'Unknown scoring version `{version_id}`.'
        else:
            ver = get_scoring_version_for_date(TU.today(), self.scoring_versions)

        end_str = ver.effective_end_date or 'present'
        return (
            f'**Fantasy PWHL Rules — `{ver.version_id}` ({ver.name})**\n'
            f'_Effective: {ver.effective_start_date} to {end_str}_\n\n'
            f'{ver.description}\n\n'
            '**League Format:**\n'
            '- **Lineup:** 3 Forwards, 2 Defense, 1 Goalie (unordered; players may be shared).\n'
            '- **Weekly Score:** Each player counts only their **highest single-game score** from the Fri–Thu week (0 games = 0 pts).\n'
            '- **Lock Time:** 1 hour before the first game after Friday 8:00 AM PT.\n'
            f'- **Carryover & Cooldown:** Lineups carry over week to week, but any player rostered **{MAX_CONSECUTIVE_WEEKS} consecutive active weeks** is auto-cleared for a 1-week cooldown.\n'
            '- **Tiebreaker:** Highest individual player score, then 2nd highest, continuing through all 6 slots (if all equal, it is a tie).'
        )

    def format_locked_lineups_announcement(self, week_key: str) -> str:
        week = self.weeks[week_key]
        week_start = date.fromisoformat(week_key)
        week_games = self._games_in_week(week_start)

        lines = [
            f"**Fantasy PWHL — Week {week['week_number']} Lineups Locked!** "
            f"({week['start_date']} to {week['end_date']})"
        ]

        for uid in sorted(self.users.keys()):
            lineup = week.get('lineups', {}).get(uid, empty_lineup())
            lines.append(f"\n**{self._user_name(uid)}**")
            for pos, bucket in POSITION_KEYS.items():
                pids = sorted(lineup.get(bucket, []), key=lambda p: self._player_display(p).lower())
                for pid in pids:
                    tid = str(self.players.get(pid, {}).get('team_id', ''))
                    p_games = [
                        g for g in week_games
                        if str(g.get('home_team_id')) == tid or str(g.get('away_team_id')) == tid
                    ]
                    sched = '; '.join(_format_schedule_entry(g, tid) for g in p_games) if p_games else '⚠️ No games this week'
                    lines.append(f"- [{pos}] **{self._player_display(pid)}** — {sched}")
                for _ in range(POSITION_LIMITS[pos] - len(pids)):
                    lines.append(f'- [{pos}] *(empty slot)*')

        return '\n'.join(lines)

    def format_stat_correction_message(self, notice: dict) -> str:
        wk = notice['week_key']
        week_num = notice['week_number']
        lines = [f'**Fantasy PWHL — Week {week_num} Stat Correction Update!**']
        for d in notice['diffs']:
            lines.append(
                f"- **{d['player_name']}** ({d['date_pt']} {d['matchup']}): "
                f"**{format_pts(d['old_score'])}** ({d['old_breakdown']}) → "
                f"**{format_pts(d['new_score'])}** ({d['new_breakdown']})"
            )

        old_res = notice.get('old_result') or {}
        new_res = notice.get('new_result') or {}
        if old_res.get('winner_user_id') != new_res.get('winner_user_id') or old_res.get('is_tie') != new_res.get('is_tie'):
            lines.append('\n**Note: This stat correction changed the matchup outcome!**')

        lines.append('')
        lines.append(self.format_matchup_message(wk))
        return '\n'.join(lines)

    # -----------------------------------------------------------------------
    # Weekly Lifecycle Actions & Scheduled Tasks
    # -----------------------------------------------------------------------

    async def _send_to_channel(self, msg: str, log_context: str = 'fantasy message'):
        if not msg or self.channel_id is None:
            return
        try:
            channel = self.discord_client.get_channel(self.channel_id)
            if not channel:
                logger.error('fantasy_pwhl._send_to_channel(): channel %s not found', self.channel_id)
                return

            max_len = 2000
            if len(msg) <= max_len:
                await channel.send(msg)
                return

            chunk = ''
            for line in msg.splitlines(keepends=True):
                if len(chunk) + len(line) > max_len and chunk:
                    await channel.send(chunk.rstrip('\n'))
                    chunk = line
                else:
                    chunk += line
            if chunk.strip():
                await channel.send(chunk.rstrip('\n'))
        except Exception:
            logger.exception('fantasy_pwhl._send_to_channel(): failed sending %s to %s', log_context, self.channel_id)

    def _queue_startup_refresh(self):
        if self._startup_refresh_queued:
            return
        self._startup_refresh_queued = True
        logger.info('fantasy_pwhl._queue_startup_refresh(): player/schedule cache empty; queuing immediate startup refresh')
        self.event_calendar.addEvent(EC.Event(TU.now(), self._startup_refresh))

    async def _startup_refresh(self):
        self._startup_refresh_queued = False
        await self.ensure_cache_loaded()
        return None

    def start_scheduled_tasks(self):
        if self.channel_id is None:
            return
        if not self.daily_task_scheduled:
            self.daily_task_scheduled = True
            next_daily = TU.next_daily_time(hour=8, include_today=True)
            logger.info('fantasy_pwhl.start_scheduled_tasks(): scheduling dailySync at %s', next_daily.isoformat())
            self.event_calendar.addEvent(EC.Event(next_daily, self.dailySync))
        if not self.players or not self.schedule:
            self._queue_startup_refresh()
        self._schedule_pending_lock_if_needed()

    def _schedule_pending_lock_if_needed(self):
        pending_key = self.get_pending_week_key()
        if not pending_key:
            return
        lock_iso = self.weeks[pending_key].get('lock_datetime_iso')
        if not lock_iso or lock_iso == self.scheduled_lock_iso:
            return

        lock_dt = TU.to_tz(datetime.fromisoformat(lock_iso))
        self.lock_generation += 1
        gen = self.lock_generation
        self.scheduled_lock_iso = lock_iso
        logger.info(
            'fantasy_pwhl._schedule_pending_lock_if_needed(): scheduling lock for week=%s at %s (gen=%d)',
            pending_key, lock_iso, gen,
        )
        self.event_calendar.addEvent(
            EC.Event(lock_dt, lambda wk=pending_key, g=gen: self.lockPendingWeek(wk, expected_generation=g))
        )

    async def lockPendingWeek(self, week_key: str, expected_generation: int | None = None):
        if expected_generation is not None and expected_generation != self.lock_generation:
            logger.info(
                'fantasy_pwhl.lockPendingWeek(): ignoring stale lock event for %s (gen=%s current=%s)',
                week_key, expected_generation, self.lock_generation,
            )
            return None

        week = self.weeks.get(week_key)
        if not week or week.get('status') != 'pending':
            return None

        week['status'] = 'active'
        self.scheduled_lock_iso = None
        logger.info(
            'fantasy_pwhl.lockPendingWeek(): LOCKED week #%d (%s) lineups=%s',
            week['week_number'], week_key, week.get('lineups'),
        )

        # Roll over next active week's pending lineups (auto-clearing 2-week cooldown players)
        self.ensure_pending_week(now=TU.now())
        self.rebuild_eligible_cache()
        self.save_state()
        self._schedule_pending_lock_if_needed()

        announcement = self.format_locked_lineups_announcement(week_key)
        await self._send_to_channel(announcement, log_context='weekly lineup lock announcement')
        return None

    async def finalizeActiveWeek(self, now: datetime | None = None):
        """Run on Friday 8:00 AM PT: finalize active week, post results + caveat + next lock time."""
        ref_now = now or TU.now()
        active_key = self.get_active_week_key()
        pending_key = self.ensure_pending_week(now=ref_now)
        self.rebuild_eligible_cache()
        self._schedule_pending_lock_if_needed()

        if not active_key:
            logger.info('fantasy_pwhl.finalizeActiveWeek(): no active week to finalize on %s', ref_now.date())
            return

        week = self.weeks[active_key]
        # Only finalize if the week's Thursday end_date has passed
        if ref_now.date() <= date.fromisoformat(week['end_date']):
            return

        week['result'] = self.compute_week_result(week)
        week['status'] = 'finalized'
        self.save_state()

        logger.info(
            'fantasy_pwhl.finalizeActiveWeek(): FINALIZED week #%d (%s) result=%s',
            week['week_number'], active_key, week['result'],
        )

        parts = [
            self.format_matchup_message(active_key),
            self.format_standings_message(),
            '_Note: Official PWHL stat corrections may still occur; if any rostered player\'s stats change, an updated result will be posted._',
        ]
        if pending_key and self.weeks[pending_key].get('lock_datetime_iso'):
            lock_pt = TU.to_tz(datetime.fromisoformat(self.weeks[pending_key]['lock_datetime_iso']))
            lock_str = lock_pt.strftime('%A, %b %d at %I:%M %p').replace(' 0', ' ') + ' PT'
            parts.append(f"**Next Roster Lock (Week {self.weeks[pending_key]['week_number']}):** {lock_str}")

        await self._send_to_channel('\n\n'.join(parts), log_context='friday weekly recap')

    async def sendThursdayPreLockWarnings(self):
        pending_key = self.ensure_pending_week()
        if not pending_key or not self.users:
            return

        week = self.weeks[pending_key]
        week_games = self._games_in_week(date.fromisoformat(pending_key))
        playing_teams = {
            str(g.get('home_team_id')) for g in week_games
        } | {
            str(g.get('away_team_id')) for g in week_games
        }

        warnings = []
        for uid in sorted(self.users.keys()):
            lineup = week.get('lineups', {}).get(uid, empty_lineup())
            issues = []
            for pos, bucket in POSITION_KEYS.items():
                missing = POSITION_LIMITS[pos] - len(lineup.get(bucket, []))
                if missing > 0:
                    issues.append(f'{missing} empty {bucket} slot{"s" if missing > 1 else ""}')
                for pid in lineup.get(bucket, []):
                    tid = str(self.players.get(pid, {}).get('team_id', ''))
                    if playing_teams and tid not in playing_teams:
                        issues.append(f"{self._player_display(pid)} has 0 games")
            if issues:
                warnings.append(f'- <@{uid}>: ' + '; '.join(issues))

        if warnings:
            lock_str = 'TBD'
            if week.get('lock_datetime_iso'):
                lock_pt = TU.to_tz(datetime.fromisoformat(week['lock_datetime_iso']))
                lock_str = lock_pt.strftime('%a %b %d at %I:%M %p').replace(' 0', ' ') + ' PT'
            msg = (
                f"**Fantasy PWHL — Week {week['week_number']} Pre-Lock Reminder** "
                f"(locks {lock_str}):\n" + '\n'.join(warnings)
            )
            await self._send_to_channel(msg, log_context='thursday pre-lock warning')

    async def dailySync(self):
        if self.channel_id is None:
            self.daily_task_scheduled = False
            return None

        now = TU.now()
        logger.info('fantasy_pwhl.dailySync(): running at %s', now.isoformat())

        try:
            await self.refresh_rosters_and_schedule(today_date=now.date())
            loop = asyncio.get_running_loop()
            correction_notices = await loop.run_in_executor(None, self.sync_completed_games_sync)
            for notice in correction_notices:
                await self._send_to_channel(
                    self.format_stat_correction_message(notice),
                    log_context='stat correction repost',
                )

            if now.weekday() == 3:  # Thursday
                await self.sendThursdayPreLockWarnings()
            elif now.weekday() == 4:  # Friday
                await self.finalizeActiveWeek(now=now)

            self._schedule_pending_lock_if_needed()
        except Exception:
            logger.exception('fantasy_pwhl.dailySync(): error during daily sync')

        return EC.Event(TU.next_daily_time(hour=8, reference_dt=now, include_today=False), self.dailySync)


# ---------------------------------------------------------------------------
# Discord Slash Commands (/fantasy)
# ---------------------------------------------------------------------------

VISIBLE_PARAM_DESC = 'Set to True to show the response to everyone (default: only visible to you).'


class FantasyPwhlDiscordCommands(app_commands.Group):
    def __init__(self, manager: FantasyPwhlManager):
        super().__init__(name='fantasy', description='Commands for 2-player Fantasy PWHL.')
        self.manager = manager
        self._background_tasks: set[asyncio.Task] = set()

    async def _add_player_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        players = self.manager.get_add_autocomplete_candidates(interaction.user.id, query=current)
        return [
            app_commands.Choice(
                name=f"{p['name']} ({p['team_code']}) [{p['position_group']}]"[:100],
                value=p['player_id'],
            )
            for p in players
        ]

    async def _remove_player_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        players = self.manager.get_remove_autocomplete_candidates(interaction.user.id, query=current)
        return [
            app_commands.Choice(
                name=f"{p['name']} ({p['team_code']}) [{p['position_group']}]"[:100],
                value=p['player_id'],
            )
            for p in players
        ]

    async def _swap_add_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        remove_pid = getattr(interaction.namespace, 'remove', None)
        players = self.manager.get_swap_add_autocomplete_candidates(
            interaction.user.id,
            remove_pid=remove_pid,
            query=current,
        )
        return [
            app_commands.Choice(
                name=f"{p['name']} ({p['team_code']}) [{p['position_group']}]"[:100],
                value=p['player_id'],
            )
            for p in players
        ]

    async def _all_player_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        players = self.manager.get_all_player_autocomplete_candidates(query=current)
        return [
            app_commands.Choice(
                name=f"{p['name']} ({p['team_code']}) [{p['position_group']}]"[:100],
                value=p['player_id'],
            )
            for p in players
        ]

    async def _send_with_cache(
        self,
        interaction: discord.Interaction,
        build_msg: typing.Callable[[], str],
        visible: bool = False,
    ):
        """Ensure roster/schedule cache is loaded (deferring if a network fetch is needed), then reply."""
        ephemeral = not visible
        if not self.manager.players or not self.manager.schedule:
            await interaction.response.defer(ephemeral=ephemeral)
            await self.manager.ensure_cache_loaded()
            await interaction.followup.send(build_msg(), ephemeral=ephemeral)
            return
        await interaction.response.send_message(build_msg(), ephemeral=ephemeral)

    @app_commands.command(name='register', description='Register as one of the two Fantasy PWHL players (binds this channel on first use).')
    @app_commands.describe(visible=VISIBLE_PARAM_DESC)
    async def register(self, interaction: discord.Interaction, visible: bool = False):
        def _build() -> str:
            _, msg = self.manager.register_user(
                interaction.user.id,
                interaction.user.display_name,
                interaction.channel_id,
            )
            return msg

        await self._send_with_cache(interaction, _build, visible=visible)

    @app_commands.command(name='add-player', description='Add an eligible PWHL player to your pending lineup.')
    @app_commands.describe(
        player='Player to add (filtered to players with games next week and open positions).',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.autocomplete(player=_add_player_autocomplete)
    async def add_player(self, interaction: discord.Interaction, player: str, visible: bool = False):
        def _build() -> str:
            ok, msg = self.manager.add_player(interaction.user.id, player)
            if ok:
                msg += '\n\n' + self.manager.format_pending_message(interaction.user.id)
            return msg

        await self._send_with_cache(interaction, _build, visible=visible)

    @app_commands.command(name='remove-player', description='Remove a player from your pending lineup.')
    @app_commands.describe(
        player='Player currently in your pending lineup to remove.',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.autocomplete(player=_remove_player_autocomplete)
    async def remove_player(self, interaction: discord.Interaction, player: str, visible: bool = False):
        ok, msg = self.manager.remove_player(interaction.user.id, player)
        if ok:
            msg += '\n\n' + self.manager.format_pending_message(interaction.user.id)
        await interaction.response.send_message(msg, ephemeral=not visible)

    @app_commands.command(name='swap-player', description='Swap a player in your pending lineup for an eligible player at the same position.')
    @app_commands.describe(
        remove='Player in your pending lineup to remove.',
        add='Eligible replacement player at the same position.',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.autocomplete(remove=_remove_player_autocomplete, add=_swap_add_autocomplete)
    async def swap_player(
        self,
        interaction: discord.Interaction,
        remove: str,
        add: str,
        visible: bool = False,
    ):
        def _build() -> str:
            ok, msg = self.manager.swap_player(interaction.user.id, remove, add)
            if ok:
                msg += '\n\n' + self.manager.format_pending_message(interaction.user.id)
            return msg

        await self._send_with_cache(interaction, _build, visible=visible)

    @app_commands.command(name='lineup', description='View your (or another user\'s) lineup and scores for a week.')
    @app_commands.describe(
        week='Optional week number (defaults to current/latest week).',
        user='Optional user whose lineup to view (defaults to you).',
        visible=VISIBLE_PARAM_DESC,
    )
    async def lineup(
        self,
        interaction: discord.Interaction,
        week: typing.Optional[int] = None,
        user: typing.Optional[discord.User] = None,
        visible: bool = False,
    ):
        target_uid = user.id if user else interaction.user.id
        wk = self.manager.get_week_key_by_number_or_default(week)
        if week is not None and wk is None:
            await interaction.response.send_message(f'Week {week} not found.', ephemeral=not visible)
            return
        await interaction.response.send_message(
            self.manager.format_lineup_message(target_uid, week_key=wk),
            ephemeral=not visible,
        )

    @app_commands.command(name='pending', description='View pending lineup for the upcoming week.')
    @app_commands.describe(
        user='Optional user whose pending lineup to view (defaults to you).',
        visible=VISIBLE_PARAM_DESC,
    )
    async def pending(
        self,
        interaction: discord.Interaction,
        user: typing.Optional[discord.User] = None,
        visible: bool = False,
    ):
        target_uid = user.id if user else interaction.user.id
        await self._send_with_cache(
            interaction,
            lambda: self.manager.format_pending_message(target_uid),
            visible=visible,
        )

    @app_commands.command(name='matchup', description='View the head-to-head matchup for a week.')
    @app_commands.describe(
        week='Optional week number (defaults to current/latest week).',
        visible=VISIBLE_PARAM_DESC,
    )
    async def matchup(
        self,
        interaction: discord.Interaction,
        week: typing.Optional[int] = None,
        visible: bool = False,
    ):
        wk = self.manager.get_week_key_by_number_or_default(week)
        if week is not None and wk is None:
            await interaction.response.send_message(f'Week {week} not found.', ephemeral=not visible)
            return
        await interaction.response.send_message(
            self.manager.format_matchup_message(week_key=wk),
            ephemeral=not visible,
        )

    @app_commands.command(name='leaders', description='View all players\' best-game scores for a week (20 per page).')
    @app_commands.describe(
        week='Optional week number (defaults to current/latest week).',
        position='Optional position filter.',
        page='Page number (default 1; 20 players per page).',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.choices(position=[
        app_commands.Choice(name='All', value='ALL'),
        app_commands.Choice(name='Forwards (F)', value='F'),
        app_commands.Choice(name='Defense (D)', value='D'),
        app_commands.Choice(name='Goalies (G)', value='G'),
    ])
    async def leaders(
        self,
        interaction: discord.Interaction,
        week: typing.Optional[int] = None,
        position: typing.Optional[app_commands.Choice[str]] = None,
        page: app_commands.Range[int, 1, 50] = 1,
        visible: bool = False,
    ):
        wk = self.manager.get_week_key_by_number_or_default(week)
        if week is not None and wk is None:
            await interaction.response.send_message(f'Week {week} not found.', ephemeral=not visible)
            return
        pos_val = None if (position is None or position.value == 'ALL') else position.value
        await interaction.response.send_message(
            self.manager.format_leaders_message(week_key=wk, position=pos_val, page=page),
            ephemeral=not visible,
        )

    @app_commands.command(name='player', description='Look up a player\'s pending-week schedule, cooldown status, and recent scores.')
    @app_commands.describe(
        player='Player to look up.',
        week='Optional specific week number for score breakdown.',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.autocomplete(player=_all_player_autocomplete)
    async def player(
        self,
        interaction: discord.Interaction,
        player: str,
        week: typing.Optional[int] = None,
        visible: bool = False,
    ):
        wk = self.manager.get_week_key_by_number_or_default(week) if week is not None else None
        if week is not None and wk is None:
            await interaction.response.send_message(f'Week {week} not found.', ephemeral=not visible)
            return
        await self._send_with_cache(
            interaction,
            lambda: self.manager.format_player_lookup_message(interaction.user.id, player, week_key=wk),
            visible=visible,
        )

    @app_commands.command(name='schedule', description='View the overall or per-team PWHL schedule for the pending week.')
    @app_commands.describe(
        team='Optional: filter the pending week schedule to a specific PWHL team.',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.choices(team=HC.PWHL_TEAM_CHOICES)
    async def schedule(
        self,
        interaction: discord.Interaction,
        team: typing.Optional[app_commands.Choice[str]] = None,
        visible: bool = False,
    ):
        team_key = team.value if team is not None else None
        await self._send_with_cache(
            interaction,
            lambda: self.manager.format_pending_schedule_message(team_key=team_key),
            visible=visible,
        )

    @app_commands.command(name='roster', description='View the cached PWHL roster for a team grouped by position.')
    @app_commands.describe(
        team='The PWHL team whose roster to view.',
        visible=VISIBLE_PARAM_DESC,
    )
    @app_commands.choices(team=HC.PWHL_TEAM_CHOICES)
    async def roster(
        self,
        interaction: discord.Interaction,
        team: app_commands.Choice[str],
        visible: bool = False,
    ):
        await self._send_with_cache(
            interaction,
            lambda: self.manager.format_team_roster_message(team.value, user_id=interaction.user.id),
            visible=visible,
        )

    @app_commands.command(name='standings', description='View the season head-to-head Fantasy PWHL standings.')
    @app_commands.describe(visible=VISIBLE_PARAM_DESC)
    async def standings(self, interaction: discord.Interaction, visible: bool = False):
        await interaction.response.send_message(self.manager.format_standings_message(), ephemeral=not visible)

    @app_commands.command(name='rules', description='View Fantasy PWHL scoring rules and league settings.')
    @app_commands.describe(
        version='Optional scoring version ID (e.g. v1). Defaults to the active version.',
        visible=VISIBLE_PARAM_DESC,
    )
    async def rules(
        self,
        interaction: discord.Interaction,
        version: typing.Optional[str] = None,
        visible: bool = False,
    ):
        await interaction.response.send_message(
            self.manager.format_rules_message(version_id=version),
            ephemeral=not visible,
        )

    @app_commands.command(name='refresh-cache', description='Force a refresh of the PWHL roster and schedule cache.')
    @app_commands.describe(visible=VISIBLE_PARAM_DESC)
    async def refresh_cache(self, interaction: discord.Interaction, visible: bool = False):
        ephemeral = not visible

        await interaction.response.send_message(
            'Started refreshing the PWHL roster and schedule cache. I will post the updated cache summary once it finishes.',
            ephemeral=ephemeral,
        )

        async def _run_refresh():
            try:
                _, summary_msg = await self.manager.force_refresh_cache()
                await interaction.followup.send(summary_msg, ephemeral=ephemeral)
            except Exception:
                logger.exception('fantasy_pwhl.refresh_cache(): failed sending follow-up cache summary')

        task = asyncio.create_task(_run_refresh())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
