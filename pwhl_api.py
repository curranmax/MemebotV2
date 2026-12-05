"""Shared PWHL HockeyTech / LeagueStat API client for MemebotV2."""

from datetime import datetime
import json
import logging
import time as time_mod
import urllib.request

import time_utils as TU

PWHL_HOCKEYTECH_BASE_URL = 'https://lscluster.hockeytech.com/feed/index.php'
PWHL_HOCKEYTECH_KEY = '446521baf8c38984'
PWHL_HOCKEYTECH_CLIENT_CODE = 'pwhl'

logger = logging.getLogger(__name__)


def _to_int(val, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _position_to_group(position: str | None, section_title: str | None = None) -> str:
    pos = (position or '').strip().upper()
    if pos in ('G', 'GOALIE', 'GOALTENDER'):
        return 'G'
    if pos in ('D', 'LD', 'RD', 'DEF', 'DEFENSE', 'DEFENDER', 'DEFENCE'):
        return 'D'
    if pos in ('F', 'C', 'LW', 'RW', 'FORWARD'):
        return 'F'

    sec = (section_title or '').strip().lower()
    if 'goalie' in sec:
        return 'G'
    if 'defen' in sec:
        return 'D'
    return 'F'


def _toi_has_played(toi) -> bool:
    if toi is None:
        return False
    s = str(toi).strip()
    if not s or s in ('0', '0:00', '00:00', '0:00:00', '00:00:00'):
        return False
    return True


def hockeytech_get_json(query: str, timeout: int = 15):
    """Perform a GET request against the PWHL HockeyTech feed and parse JSON/JSONP."""
    url = (
        f'{PWHL_HOCKEYTECH_BASE_URL}'
        f'?key={PWHL_HOCKEYTECH_KEY}&client_code={PWHL_HOCKEYTECH_CLIENT_CODE}&fmt=json&{query}'
    )
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    start_ts = time_mod.monotonic()
    logger.debug('pwhl_api.hockeytech_get_json(): requesting query=%s', query)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, 'status', 200)
            raw_bytes = response.read()
        elapsed_ms = int((time_mod.monotonic() - start_ts) * 1000)
        raw = raw_bytes.decode('utf-8').strip()
        if raw.startswith('(') and raw.endswith(')'):
            raw = raw[1:-1]
        data = json.loads(raw)
        logger.info(
            'pwhl_api.hockeytech_get_json(): query=%s status=%s bytes=%d elapsed_ms=%d',
            query, status, len(raw_bytes), elapsed_ms,
        )
        return data
    except Exception:
        elapsed_ms = int((time_mod.monotonic() - start_ts) * 1000)
        logger.exception(
            'pwhl_api.hockeytech_get_json(): FAILED query=%s elapsed_ms=%d',
            query, elapsed_ms,
        )
        raise


def fetch_seasons() -> list[dict]:
    data = hockeytech_get_json('feed=modulekit&view=seasons')
    seasons = data.get('SiteKit', {}).get('Seasons', [])
    logger.debug('pwhl_api.fetch_seasons(): fetched %d seasons', len(seasons))
    return seasons


def get_current_regular_season_id(today_date=None, seasons: list[dict] | None = None) -> str | None:
    if seasons is None:
        seasons = fetch_seasons()
    regular_seasons = [
        s for s in seasons
        if str(s.get('career')) == '1' and str(s.get('playoff')) == '0'
    ]
    if not regular_seasons:
        chosen = str(seasons[0]['season_id']) if seasons and seasons[0].get('season_id') else None
        logger.info('pwhl_api.get_current_regular_season_id(): no regular seasons found, fallback=%s', chosen)
        return chosen

    today_iso = (today_date or TU.today()).isoformat()
    for s in regular_seasons:
        start_d = s.get('start_date') or ''
        end_d = s.get('end_date') or ''
        if start_d and end_d and start_d <= today_iso <= end_d:
            logger.info(
                'pwhl_api.get_current_regular_season_id(): matched active season_id=%s (%s) for %s',
                s['season_id'], s.get('season_name'), today_iso,
            )
            return str(s['season_id'])

    chosen = str(regular_seasons[0]['season_id'])
    logger.info(
        'pwhl_api.get_current_regular_season_id(): using latest regular season_id=%s (%s) for %s',
        chosen, regular_seasons[0].get('season_name'), today_iso,
    )
    return chosen


def get_latest_preseason_id(seasons: list[dict] | None = None) -> str | None:
    if seasons is None:
        seasons = fetch_seasons()
    for s in seasons:
        name = str(s.get('season_name', '')).lower()
        if str(s.get('career')) == '0' or 'pre' in name:
            return str(s['season_id'])
    return None


def fetch_standings(season_id: str | None = None, today_date=None) -> list[dict]:
    if season_id is None:
        season_id = get_current_regular_season_id(today_date=today_date)
    if not season_id:
        return []

    data = hockeytech_get_json(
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
    logger.info('pwhl_api.fetch_standings(): season_id=%s returned %d team rows', season_id, len(rows))
    return rows


def fetch_teams(season_id: str | None = None, today_date=None) -> list[dict]:
    if season_id is None:
        season_id = get_current_regular_season_id(today_date=today_date)
    if not season_id:
        return []

    data = hockeytech_get_json(f'feed=modulekit&view=teamsbyseason&season_id={season_id}')
    teams = data.get('SiteKit', {}).get('Teamsbyseason', [])
    logger.info('pwhl_api.fetch_teams(): season_id=%s returned %d teams', season_id, len(teams))
    return teams


def fetch_team_roster(team_id: str, season_id: str, team_code: str = '') -> list[dict]:
    data = hockeytech_get_json(
        f'feed=statviewfeed&view=roster&team_id={team_id}&season_id={season_id}&site_id=0'
    )
    players = []
    roster_blocks = data.get('roster', []) if isinstance(data, dict) else []
    for block in roster_blocks:
        for section in block.get('sections', []):
            sec_title = section.get('title', '')
            if 'coach' in sec_title.lower():
                continue
            for item in section.get('data', []):
                row = item.get('row', {})
                pid = row.get('player_id')
                name = (row.get('name') or '').strip()
                if not pid or not name:
                    continue
                pos_detail = (row.get('position') or '').strip()
                players.append({
                    'player_id': str(pid),
                    'name': name,
                    'team_id': str(team_id),
                    'team_code': team_code,
                    'position_group': _position_to_group(pos_detail, sec_title),
                    'position_detail': pos_detail,
                    'jersey_number': str(row.get('tp_jersey_number') or '').strip(),
                })
    logger.debug(
        'pwhl_api.fetch_team_roster(): team_id=%s (%s) season_id=%s -> %d players',
        team_id, team_code, season_id, len(players),
    )
    return players


def fetch_all_rosters(
    season_id: str | None = None,
    today_date=None,
    allow_preseason_fallback: bool = True,
) -> tuple[dict[str, dict], dict]:
    """Fetch all rostered players across all teams in the season.

    Falls back to the latest pre-season rosters if the active regular season has no
    published rosters yet (e.g., prior to Opening Day roster cutdowns).
    """
    seasons = fetch_seasons()
    if season_id is None:
        season_id = get_current_regular_season_id(today_date=today_date, seasons=seasons)

    used_preseason_fallback = False
    roster_season_id = season_id

    teams = fetch_teams(season_id=season_id)
    players: dict[str, dict] = {}
    failed_teams: list[str] = []

    def _fetch_team_with_retry(tid: str, sid: str, tcode: str) -> list[dict] | None:
        for attempt in range(2):
            try:
                return fetch_team_roster(tid, sid, team_code=tcode)
            except Exception:
                if attempt == 0:
                    logger.warning(
                        'pwhl_api.fetch_all_rosters(): transient failure fetching team_id=%s (%s) season_id=%s; retrying',
                        tid, tcode, sid,
                    )
                else:
                    logger.exception(
                        'pwhl_api.fetch_all_rosters(): failed fetching team_id=%s (%s) season_id=%s after retry',
                        tid, tcode, sid,
                    )
        return None

    for team in teams:
        tid = str(team.get('id', ''))
        tcode = str(team.get('code', '')).strip()
        if not tid:
            continue
        team_players = _fetch_team_with_retry(tid, roster_season_id, tcode)
        if team_players is None:
            failed_teams.append(tid)
            continue
        for p in team_players:
            players[p['player_id']] = p

    if not players and not failed_teams and allow_preseason_fallback:
        pre_id = get_latest_preseason_id(seasons=seasons)
        if pre_id and pre_id != season_id:
            logger.warning(
                'pwhl_api.fetch_all_rosters(): regular season_id=%s returned 0 players; '
                'falling back to pre-season season_id=%s',
                season_id, pre_id,
            )
            used_preseason_fallback = True
            roster_season_id = pre_id
            pre_teams = fetch_teams(season_id=pre_id) or teams
            for team in pre_teams:
                tid = str(team.get('id', ''))
                tcode = str(team.get('code', '')).strip()
                if not tid:
                    continue
                team_players = _fetch_team_with_retry(tid, pre_id, tcode)
                if team_players is None:
                    failed_teams.append(tid)
                    continue
                for p in team_players:
                    players[p['player_id']] = p

    pos_counts = {'F': 0, 'D': 0, 'G': 0}
    for p in players.values():
        pos_counts[p['position_group']] = pos_counts.get(p['position_group'], 0) + 1

    meta = {
        'season_id': str(season_id) if season_id else None,
        'roster_season_id': str(roster_season_id) if roster_season_id else None,
        'used_preseason_fallback': used_preseason_fallback,
        'team_count': len(teams),
        'player_count': len(players),
        'position_counts': pos_counts,
        'failed_teams': failed_teams,
        'fetched_at': TU.now().isoformat(),
    }
    logger.info('pwhl_api.fetch_all_rosters(): summary=%s', meta)
    return players, meta


def fetch_schedule(season_id: str | None = None, today_date=None) -> list[dict]:
    if season_id is None:
        season_id = get_current_regular_season_id(today_date=today_date)
    if not season_id:
        return []

    data = hockeytech_get_json(f'feed=modulekit&view=schedule&season_id={season_id}')
    raw_games = data.get('SiteKit', {}).get('Schedule', [])
    games = []
    for g in raw_games:
        gid = str(g.get('game_id') or g.get('id') or '').strip()
        iso_str = g.get('GameDateISO8601') or g.get('date_time_played')
        if not gid or not iso_str:
            continue
        try:
            start_pt = TU.to_tz(datetime.fromisoformat(iso_str))
        except ValueError:
            logger.warning('pwhl_api.fetch_schedule(): unparseable date %r for game_id=%s', iso_str, gid)
            continue

        games.append({
            'game_id': gid,
            'season_id': str(g.get('season_id') or season_id),
            'start_pt_iso': start_pt.isoformat(),
            'date_pt': start_pt.date().isoformat(),
            'away_team_id': str(g.get('visiting_team') or ''),
            'away_code': str(g.get('visiting_team_code') or '').strip(),
            'away_name': str(g.get('visiting_team_name') or '').strip(),
            'home_team_id': str(g.get('home_team') or ''),
            'home_code': str(g.get('home_team_code') or '').strip(),
            'home_name': str(g.get('home_team_name') or '').strip(),
            'venue_name': str(g.get('venue_name') or '').strip(),
            'is_final': str(g.get('final') or '0') == '1',
            'is_started': str(g.get('started') or '0') == '1',
            'away_goals': _to_int(g.get('visiting_goal_count')),
            'home_goals': _to_int(g.get('home_goal_count')),
        })

    games.sort(key=lambda x: x['start_pt_iso'])
    logger.info('pwhl_api.fetch_schedule(): season_id=%s returned %d games', season_id, len(games))
    return games


def parse_game_summary(game_id: str, raw_summary: dict) -> dict:
    """Extract normalized per-game skater and goalie stats (including PPP/SHP) from a gameSummary payload."""
    ppp_counts: dict[str, int] = {}
    shp_counts: dict[str, int] = {}

    for period in raw_summary.get('periods', []) or []:
        for goal in period.get('goals', []) or []:
            props = goal.get('properties') or {}
            is_pp = str(props.get('isPowerPlay') or '0') == '1'
            is_sh = str(props.get('isShortHanded') or '0') == '1'
            if not is_pp and not is_sh:
                continue

            involved_ids = []
            scorer = goal.get('scoredBy') or {}
            if scorer.get('id') is not None:
                involved_ids.append(str(scorer['id']))
            for assist in goal.get('assists', []) or []:
                if assist.get('id') is not None:
                    involved_ids.append(str(assist['id']))

            for pid in involved_ids:
                if is_pp:
                    ppp_counts[pid] = ppp_counts.get(pid, 0) + 1
                if is_sh:
                    shp_counts[pid] = shp_counts.get(pid, 0) + 1

    skaters: dict[str, dict] = {}
    goalies: dict[str, dict] = {}
    skipped_backups = 0

    for side_key in ('visitingTeam', 'homeTeam'):
        team_block = raw_summary.get(side_key) or {}
        team_info = team_block.get('info') or {}
        team_id = str(team_info.get('id') or '')
        team_code = str(team_info.get('abbreviation') or '').strip()

        for sk in team_block.get('skaters', []) or []:
            info = sk.get('info') or {}
            stats = sk.get('stats') or {}
            if info.get('id') is None:
                continue
            pid = str(info['id'])
            name = f"{info.get('firstName', '')} {info.get('lastName', '')}".strip()
            pos_detail = str(info.get('position') or '').strip()
            skaters[pid] = {
                'player_id': pid,
                'name': name,
                'team_id': team_id,
                'team_code': team_code,
                'position_group': _position_to_group(pos_detail),
                'position_detail': pos_detail,
                'goals': _to_int(stats.get('goals')),
                'assists': _to_int(stats.get('assists')),
                'points': _to_int(stats.get('points')),
                'ppp': ppp_counts.get(pid, 0),
                'shp': shp_counts.get(pid, 0),
                'shots': _to_int(stats.get('shots')),
                'blocked_shots': _to_int(stats.get('blockedShots')),
                'hits': _to_int(stats.get('hits')),
                'plus_minus': _to_int(stats.get('plusMinus')),
                'pim': _to_int(stats.get('penaltyMinutes')),
                'faceoff_wins': _to_int(stats.get('faceoffWins')),
                'faceoff_attempts': _to_int(stats.get('faceoffAttempts')),
                'toi': str(stats.get('toi') or ''),
            }

        # Map goalie decision results from goalieLog
        goalie_results: dict[str, str] = {}
        for glog in team_block.get('goalieLog', []) or []:
            ginfo = glog.get('info') or {}
            if ginfo.get('id') is not None:
                res = str(glog.get('result') or '').strip().upper()
                if res:
                    goalie_results[str(ginfo['id'])] = res

        team_active_goalies = []
        for g in team_block.get('goalies', []) or []:
            info = g.get('info') or {}
            stats = g.get('stats') or {}
            if info.get('id') is None:
                continue
            pid = str(info['id'])
            toi = stats.get('timeOnIce')
            if not _toi_has_played(toi):
                skipped_backups += 1
                logger.debug(
                    'pwhl_api.parse_game_summary(): skipping dressed backup goalie pid=%s game_id=%s toi=%r',
                    pid, game_id, toi,
                )
                continue
            team_active_goalies.append((pid, info, stats, _to_int(g.get('starting')) == 1))

        for pid, info, stats, is_starting in team_active_goalies:
            name = f"{info.get('firstName', '')} {info.get('lastName', '')}".strip()
            saves = _to_int(stats.get('saves'))
            shots_against = _to_int(stats.get('shotsAgainst'))
            goals_against = _to_int(stats.get('goalsAgainst'))
            result = goalie_results.get(pid, '')
            is_win = result == 'W'
            is_shutout = is_win and goals_against == 0 and len(team_active_goalies) == 1
            goalies[pid] = {
                'player_id': pid,
                'name': name,
                'team_id': team_id,
                'team_code': team_code,
                'position_group': 'G',
                'position_detail': 'G',
                'saves': saves,
                'shots_against': shots_against,
                'goals_against': goals_against,
                'toi': str(stats.get('timeOnIce') or ''),
                'starting': is_starting,
                'result': result,
                'is_win': is_win,
                'is_shutout': is_shutout,
            }

    logger.info(
        'pwhl_api.parse_game_summary(): game_id=%s parsed skaters=%d active_goalies=%d skipped_backups=%d',
        game_id, len(skaters), len(goalies), skipped_backups,
    )
    return {
        'game_id': str(game_id),
        'skaters': skaters,
        'goalies': goalies,
    }


def fetch_game_summary(game_id: str) -> dict:
    raw = hockeytech_get_json(f'feed=statviewfeed&view=gameSummary&game_id={game_id}&site_id=0')
    return parse_game_summary(str(game_id), raw)
