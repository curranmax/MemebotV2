import os
import sys
import shutil
import tempfile
import unittest
from datetime import date, time
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord
from discord import app_commands

import event_calendar as EC
import fantasy_pwhl as FP
import pwhl_api
import time_utils as TU


def run_coro_sync(coro):
    """Drive a coroutine whose awaited operations resolve synchronously (avoids OS socketpairs)."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


class FakeChannel:
    def __init__(self):
        self.sent_messages: list[str] = []

    async def send(self, msg: str):
        self.sent_messages.append(msg)


class FakeApi:
    """In-memory fake PWHL API for deterministic user-journey tests."""

    def __init__(self, players: dict[str, dict], schedule: list[dict], summaries: dict[str, dict] | None = None):
        self.players = players
        self.schedule = schedule
        self.summaries = summaries or {}
        self.meta = {
            'season_id': '11',
            'roster_season_id': '11',
            'used_preseason_fallback': False,
            'team_count': 4,
            'player_count': len(players),
            'position_counts': {'F': 0, 'D': 0, 'G': 0},
        }

    def fetch_all_rosters(self, season_id=None, today_date=None, allow_preseason_fallback=True):
        return dict(self.players), dict(self.meta)

    def fetch_schedule(self, season_id=None, today_date=None):
        return [dict(g) for g in self.schedule]

    def fetch_game_summary(self, game_id: str):
        return self.summaries[str(game_id)]


def make_sample_players() -> dict[str, dict]:
    # 4 teams: SEA (8), VAN (9), BOS (1), NY (4)
    specs = [
        # Forwards
        ('101', 'Hannah Bilka', '8', 'SEA', 'F', 'LW'),
        ('102', 'Hilary Knight', '8', 'SEA', 'F', 'RW'),
        ('103', 'Sarah Nurse', '9', 'VAN', 'F', 'LW'),
        ('104', 'Alina Muller', '1', 'BOS', 'F', 'C'),
        ('105', 'Sarah Fillier', '4', 'NY', 'F', 'C'),
        ('106', 'Alex Carpenter', '4', 'NY', 'F', 'C'),
        # Defense
        ('201', 'Megan Keller', '1', 'BOS', 'D', 'LD'),
        ('202', 'Claire Thompson', '9', 'VAN', 'D', 'RD'),
        ('203', 'Ella Shelton', '4', 'NY', 'D', 'LD'),
        ('204', 'Cayla Barnes', '8', 'SEA', 'D', 'RD'),
        # Goalies
        ('301', 'Aerin Frankel', '1', 'BOS', 'G', 'G'),
        ('302', 'Emerance Maschmeyer', '9', 'VAN', 'G', 'G'),
        ('303', 'Corinne Schroeder', '4', 'NY', 'G', 'G'),
        ('304', 'Kristen Campbell', '8', 'SEA', 'G', 'G'),
    ]
    return {
        pid: {
            'player_id': pid,
            'name': name,
            'team_id': tid,
            'team_code': tcode,
            'position_group': pos_g,
            'position_detail': pos_d,
            'jersey_number': '10',
        }
        for pid, name, tid, tcode, pos_g, pos_d in specs
    }


def make_game(
    gid: str,
    game_date: date,
    hour_pt: int,
    away_id: str,
    away_code: str,
    away_name: str,
    home_id: str,
    home_code: str,
    home_name: str,
    venue: str = 'Climate Pledge Arena | Seattle',
    is_final: bool = False,
) -> dict:
    start_pt = TU.combine_in_tz(game_date, time(hour_pt, 0))
    return {
        'game_id': gid,
        'season_id': '11',
        'start_pt_iso': start_pt.isoformat(),
        'date_pt': game_date.isoformat(),
        'away_team_id': away_id,
        'away_code': away_code,
        'away_name': away_name,
        'home_team_id': home_id,
        'home_code': home_code,
        'home_name': home_name,
        'venue_name': venue,
        'is_final': is_final,
        'is_started': is_final,
        'away_goals': 0,
        'home_goals': 0,
    }


class FantasyPwhlUserJourneysTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmp_dir, 'fantasy_pwhl.json')
        self.cache_path = os.path.join(self.tmp_dir, 'pwhl_players_cache.json')
        self.channel = FakeChannel()
        self.client = MagicMock()
        self.client.get_channel.return_value = self.channel
        self.ec = EC.EventCalendar(self.client)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _create_manager(self, api: FakeApi, now_dt=None, scoring_versions=None) -> FP.FantasyPwhlManager:
        mgr = FP.FantasyPwhlManager(
            discord_client=self.client,
            event_calendar=self.ec,
            state_fname=self.state_path,
            player_cache_fname=self.cache_path,
            scoring_versions=scoring_versions,
            api_module=api,
        )
        if now_dt is not None:
            with patch('fantasy_pwhl.TU.now', return_value=now_dt), \
                 patch('fantasy_pwhl.TU.today', return_value=now_dt.date()):
                mgr.refresh_rosters_and_schedule_sync(today_date=now_dt.date())
        return mgr

    # -----------------------------------------------------------------------
    # Journey 1: Registration & Dedicated Channel Binding
    # -----------------------------------------------------------------------
    def test_registration_and_channel_binding(self):
        players = make_sample_players()
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)

        # User 1 registers in channel 555 -> binds channel 555
        ok, msg = mgr.register_user(1001, 'Alice', 555)
        self.assertTrue(ok)
        self.assertEqual(mgr.channel_id, 555)
        self.assertIn('bound Fantasy PWHL', msg)

        # Duplicate registration by Alice rejected
        ok_dup, _ = mgr.register_user(1001, 'Alice', 555)
        self.assertFalse(ok_dup)

        # User 2 tries registering in a DIFFERENT channel (999) -> rejected
        ok_wrong, msg_wrong = mgr.register_user(1002, 'Bob', 999)
        self.assertFalse(ok_wrong)
        self.assertIn('<#555>', msg_wrong)
        self.assertNotIn('1002', mgr.users)

        # User 2 registers in channel 555 -> succeeds
        ok2, _ = mgr.register_user(1002, 'Bob', 555)
        self.assertTrue(ok2)
        self.assertEqual(set(mgr.users.keys()), {'1001', '1002'})

        # User 3 tries to register -> rejected (max 2 players)
        ok3, msg3 = mgr.register_user(1003, 'Charlie', 555)
        self.assertFalse(ok3)
        self.assertIn('2 registered players', msg3)

    # -----------------------------------------------------------------------
    # Journey 2: Unordered Lineup Building, Autocomplete, Swap & Shared Picks
    # -----------------------------------------------------------------------
    def test_unordered_lineup_building_autocomplete_and_swap(self):
        players = make_sample_players()
        # Week 1: SEA, VAN, BOS play; NY (team 4) has NO games in Week 1
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
            make_game('2', date(2026, 12, 6), 14, '1', 'BOS', 'Boston Fleet', '8', 'SEA', 'Seattle Torrent'),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(12, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)

        with patch('fantasy_pwhl.TU.now', return_value=now_dt):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)

            # Autocomplete should NOT suggest NY players (0 games in Week 1)
            add_cands = mgr.get_add_autocomplete_candidates(1001)
            cand_ids = {p['player_id'] for p in add_cands}
            self.assertNotIn('105', cand_ids)  # Sarah Fillier (NY)
            self.assertIn('101', cand_ids)  # Hannah Bilka (SEA)

            # Manually trying to add a 0-game player fails
            ok_bye, msg_bye = mgr.add_player(1001, '105')
            self.assertFalse(ok_bye)
            self.assertIn('no games scheduled', msg_bye)

            # Add 3 forwards, 2 defense, 1 goalie in mixed order
            self.assertTrue(mgr.add_player(1001, '301')[0])  # G: Frankel
            self.assertTrue(mgr.add_player(1001, '101')[0])  # F: Bilka
            self.assertTrue(mgr.add_player(1001, '201')[0])  # D: Keller
            self.assertTrue(mgr.add_player(1001, '102')[0])  # F: Knight
            self.assertTrue(mgr.add_player(1001, '202')[0])  # D: Thompson
            self.assertTrue(mgr.add_player(1001, '103')[0])  # F: Nurse

            # Goalie slot is now full -> autocomplete should have NO goalies (and no open slots left!)
            self.assertEqual(mgr.get_add_autocomplete_candidates(1001), [])

            # Adding a 4th forward fails
            ok_4th, msg_4th = mgr.add_player(1001, '104')
            self.assertFalse(ok_4th)
            self.assertIn('full', msg_4th)

            # Swap autocomplete for removing a Forward (101) only suggests eligible Forwards (104)
            swap_cands = mgr.get_swap_add_autocomplete_candidates(1001, remove_pid='101')
            self.assertEqual([p['player_id'] for p in swap_cands], ['104'])

            # Cross-position swap (remove F 101, add G 302) rejected
            ok_cross, msg_cross = mgr.swap_player(1001, '101', '302')
            self.assertFalse(ok_cross)
            self.assertIn('Position mismatch', msg_cross)

            # Valid swap F 101 -> F 104 succeeds
            ok_swap, _ = mgr.swap_player(1001, '101', '104')
            self.assertTrue(ok_swap)
            lu = mgr.weeks['2026-12-04']['lineups']['1001']
            self.assertEqual(set(lu['forwards']), {'102', '103', '104'})

            # Bob can pick the exact same players as Alice (shared players allowed)
            self.assertTrue(mgr.add_player(1002, '102')[0])
            self.assertTrue(mgr.add_player(1002, '301')[0])

            # Remove player works and re-opens slot
            self.assertTrue(mgr.remove_player(1001, '104')[0])
            self.assertEqual(set(mgr.weeks['2026-12-04']['lineups']['1001']['forwards']), {'102', '103'})

    # -----------------------------------------------------------------------
    # Journey 3: Dynamic Lock (1 Hr Before First Game After Fri 8 AM PT)
    # -----------------------------------------------------------------------
    def test_dynamic_lock_time_and_locked_announcement(self):
        players = make_sample_players()
        schedule = [
            # Week 1 (Dec 4-10): first game is Saturday Dec 5 at 12:00 PM PT -> locks Sat 11:00 AM PT
            make_game(
                '1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes',
                venue='Ball Arena | Denver',
            ),
            # Week 2 (Dec 11-17): first game is Friday Dec 11 at 4:00 PM PT -> locks Fri 3:00 PM PT
            make_game(
                '2', date(2026, 12, 11), 16, '1', 'BOS', 'Boston Fleet', '4', 'NY', 'New York Sirens',
                venue='Madison Square Garden | New York',
            ),
        ]
        now_thu = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_thu)

        with patch('fantasy_pwhl.TU.now', return_value=now_thu):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            self.assertTrue(mgr.add_player(1001, '101')[0])

        w1 = mgr.weeks['2026-12-04']
        self.assertEqual(w1['lock_datetime_iso'], TU.combine_in_tz(date(2026, 12, 5), time(11, 0)).isoformat())

        # Attempting edit at Saturday 11:05 AM PT (after lock) is rejected
        after_lock = TU.combine_in_tz(date(2026, 12, 5), time(11, 5))
        with patch('fantasy_pwhl.TU.now', return_value=after_lock):
            ok_late, msg_late = mgr.add_player(1001, '102')
            self.assertFalse(ok_late)
            self.assertIn('locked', msg_late)

            # Execute lockPendingWeek -> locks W1, posts lineups + schedules (with Takeover note), creates W2 pending
            run_coro_sync(mgr.lockPendingWeek('2026-12-04'))

        self.assertEqual(mgr.weeks['2026-12-04']['status'], 'active')
        self.assertEqual(len(self.channel.sent_messages), 1)
        announcement = self.channel.sent_messages[0]
        self.assertIn('Week 1 Lineups Locked!', announcement)
        self.assertIn('Hannah Bilka', announcement)
        self.assertIn('(in Denver)', announcement)

        # Week 2 pending week should exist with Friday 3:00 PM PT lock
        self.assertIn('2026-12-11', mgr.weeks)
        w2 = mgr.weeks['2026-12-11']
        self.assertEqual(w2['status'], 'pending')
        self.assertEqual(w2['lock_datetime_iso'], TU.combine_in_tz(date(2026, 12, 11), time(15, 0)).isoformat())

    # -----------------------------------------------------------------------
    # Journey 4: Boxscore Parsing (PPP/SHP, Backup Skip), Best-Game & Negative Goalie
    # -----------------------------------------------------------------------
    def test_boxscore_parsing_best_game_and_negative_goalie(self):
        # Verify raw HockeyTech gameSummary parsing (PPP, SHP, backup skip, shutout)
        raw_summary = {
            'periods': [
                {
                    'goals': [
                        {
                            'scoredBy': {'id': 101},
                            'assists': [{'id': 201}],
                            'properties': {'isPowerPlay': '1', 'isShortHanded': '0'},
                        },
                        {
                            'scoredBy': {'id': 101},
                            'assists': [],
                            'properties': {'isPowerPlay': '0', 'isShortHanded': '1'},
                        },
                    ]
                }
            ],
            'visitingTeam': {
                'info': {'id': 8, 'abbreviation': 'SEA'},
                'skaters': [
                    {
                        'info': {'id': 101, 'firstName': 'Hannah', 'lastName': 'Bilka', 'position': 'LW'},
                        'stats': {'goals': 2, 'assists': 0, 'points': 2, 'shots': 5, 'blockedShots': 1, 'hits': 2, 'toi': '20:00'},
                    },
                ],
                'goalies': [
                    {
                        'info': {'id': 304, 'firstName': 'Kristen', 'lastName': 'Campbell', 'position': 'G'},
                        'stats': {'saves': 18, 'shotsAgainst': 22, 'goalsAgainst': 4, 'timeOnIce': '58:00'},
                        'starting': 1,
                    },
                    {
                        # Dressed backup who did not play -> MUST be skipped
                        'info': {'id': 399, 'firstName': 'Backup', 'lastName': 'Goalie', 'position': 'G'},
                        'stats': {'saves': 0, 'shotsAgainst': 0, 'goalsAgainst': 0, 'timeOnIce': None},
                        'starting': 0,
                    },
                ],
                'goalieLog': [{'info': {'id': 304}, 'result': 'L'}],
            },
            'homeTeam': {
                'info': {'id': 1, 'abbreviation': 'BOS'},
                'skaters': [
                    {
                        'info': {'id': 201, 'firstName': 'Megan', 'lastName': 'Keller', 'position': 'LD'},
                        'stats': {'goals': 0, 'assists': 1, 'points': 1, 'shots': 2, 'blockedShots': 4, 'hits': 2, 'toi': '24:00'},
                    },
                ],
                'goalies': [
                    {
                        'info': {'id': 301, 'firstName': 'Aerin', 'lastName': 'Frankel', 'position': 'G'},
                        'stats': {'saves': 30, 'shotsAgainst': 30, 'goalsAgainst': 0, 'timeOnIce': '60:00'},
                        'starting': 1,
                    },
                ],
                'goalieLog': [{'info': {'id': 301}, 'result': 'W'}],
            },
        }

        parsed = pwhl_api.parse_game_summary('10', raw_summary)
        self.assertNotIn('399', parsed['goalies'])  # backup skipped
        self.assertEqual(parsed['skaters']['101']['ppp'], 1)
        self.assertEqual(parsed['skaters']['101']['shp'], 1)
        self.assertTrue(parsed['goalies']['301']['is_shutout'])
        self.assertFalse(parsed['goalies']['304']['is_win'])

        # Check exact v1 math:
        # Bilka (101): 2G(6) + 1PPP(0.5) + 1SHP(1.0) + 5SOG(2.0) + 1BLK(0.5) + 2HIT(0.4) = 10.4
        # Campbell (304): 18SV(4.5) - 4GA(6.0) = -1.5 (negative allowed!)
        # Frankel (301): 30SV(7.5) + W(3.0) + SO(3.0) = 13.5
        players = make_sample_players()
        g1 = make_game('10', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '1', 'BOS', 'Boston Fleet', is_final=True)
        g2 = make_game('11', date(2026, 12, 8), 16, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True)
        g3 = make_game('12', date(2026, 12, 10), 19, '8', 'SEA', 'Seattle Torrent', '4', 'NY', 'New York Sirens', is_final=False)

        # In game 11, Bilka only scores 1.2 pts (3 SOG) -> Week 1 best must remain 10.4!
        summary_g2 = {
            'game_id': '11',
            'skaters': {
                '101': {
                    'player_id': '101', 'name': 'Hannah Bilka', 'team_id': '8', 'team_code': 'SEA',
                    'position_group': 'F', 'goals': 0, 'assists': 0, 'ppp': 0, 'shp': 0,
                    'shots': 3, 'blocked_shots': 0, 'hits': 0,
                }
            },
            'goalies': {},
        }

        api = FakeApi(players, [g1, g2, g3], summaries={'10': parsed, '11': summary_g2})
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(api, now_dt=now_dt)

        with patch('fantasy_pwhl.TU.now', return_value=now_dt):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '101')  # Bilka (2 played + 1 upcoming)
            mgr.add_player(1001, '304')  # Campbell (-1.5)
            mgr.add_player(1002, '301')  # Frankel (+13.5)
            mgr.add_player(1002, '103')  # Nurse (0 games played -> 0 pts)

        run_coro_sync(mgr.lockPendingWeek('2026-12-04'))
        mgr.sync_completed_games_sync(week_keys=['2026-12-04'])

        res = mgr.compute_week_result(mgr.weeks['2026-12-04'])
        self.assertEqual(res['player_best_scores']['1001']['101'], 10.4)
        self.assertEqual(res['player_best_scores']['1001']['304'], -1.5)  # Negative goalie score!
        self.assertEqual(res['totals']['1001'], 8.9)  # 10.4 + (-1.5)
        self.assertEqual(res['player_best_scores']['1002']['301'], 13.5)
        self.assertEqual(res['player_best_scores']['1002']['103'], 0.0)
        self.assertEqual(res['totals']['1002'], 13.5)

        # Verify /fantasy lineup shows both played games AND upcoming game with opponent + date
        lineup_msg = mgr.format_lineup_message(1001, week_key='2026-12-04')
        self.assertIn('10.4 pts', lineup_msg)
        self.assertIn('1.2 pts', lineup_msg)
        self.assertIn('@ NY', lineup_msg)
        self.assertIn('Thu Dec 10', lineup_msg)
        self.assertIn('-1.5 pts', lineup_msg)

    # -----------------------------------------------------------------------
    # Journey 5 & 6: Carryover, 2-Week Consecutive Limit & 0-Game Break Pause
    # -----------------------------------------------------------------------
    def test_carryover_two_week_cooldown_and_break_week_pause(self):
        players = make_sample_players()
        # Week 1: Dec 4-10, Week 2: Dec 11-17, BREAK WEEK (0 games!): Dec 18-24, Week 3 (active #3): Dec 25-31, Week 4 (#4): Jan 1-7
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
            make_game('2', date(2026, 12, 12), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
            # Dec 18-24 intentionally has 0 games!
            make_game('3', date(2026, 12, 26), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
            make_game('4', date(2027, 1, 2), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
        ]
        now_w1 = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_w1)

        with patch('fantasy_pwhl.TU.now', return_value=now_w1):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '101')  # Bilka
            mgr.add_player(1001, '102')  # Knight

        # Lock Week 1 (Dec 4) -> rolls over to Week 2 (Dec 11) with both Bilka & Knight carried over
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 5), time(11, 0))):
            run_coro_sync(mgr.lockPendingWeek('2026-12-04'))
        self.assertEqual(set(mgr.weeks['2026-12-11']['lineups']['1001']['forwards']), {'101', '102'})

        # Finalize Week 1 & Lock Week 2 (Dec 11)
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 11), time(8, 0))):
            run_coro_sync(mgr.finalizeActiveWeek())
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 12), time(11, 0))):
            run_coro_sync(mgr.lockPendingWeek('2026-12-11'))

        # Break week Dec 18-24 MUST be skipped (not created as active); next pending week is Dec 25 (Week #3)!
        self.assertNotIn('2026-12-18', mgr.weeks)
        self.assertIn('2026-12-25', mgr.weeks)
        w3 = mgr.weeks['2026-12-25']
        self.assertEqual(w3['week_number'], 3)

        # Bilka & Knight were used in 2 consecutive active weeks (W1 & W2) -> auto-cleared from W3 (empty slots!)
        self.assertEqual(w3['lineups']['1001']['forwards'], [])
        self.assertEqual(set(w3['cleared_on_carryover']['1001']), {'101', '102'})

        # Trying to re-add Bilka in Week 3 is blocked (cooldown still active despite break week!)
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 22), time(10, 0))):
            cands = {p['player_id'] for p in mgr.get_add_autocomplete_candidates(1001)}
            self.assertNotIn('101', cands)
            ok_cd, msg_cd = mgr.add_player(1001, '101')
            self.assertFalse(ok_cd)
            self.assertIn('cooldown', msg_cd)
            # Can add Sarah Nurse (103) while leaving other forward slots empty
            self.assertTrue(mgr.add_player(1001, '103')[0])

        # Lock Week 3 -> rolls over to Week 4 (Jan 1) -> Bilka (101) is eligible again!
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 25), time(8, 0))):
            run_coro_sync(mgr.finalizeActiveWeek())
        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 26), time(11, 0))):
            run_coro_sync(mgr.lockPendingWeek('2026-12-25'))

        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 28), time(10, 0))):
            ok_back, _ = mgr.add_player(1001, '101')
            self.assertTrue(ok_back)

    # -----------------------------------------------------------------------
    # Journey 7: Carried-Over 0-Game Player Warning & Thursday Pre-Lock Alert
    # -----------------------------------------------------------------------
    def test_zero_game_carryover_warning_and_thursday_reminder(self):
        players = make_sample_players()
        schedule = [
            # Week 1: SEA & BOS play
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '1', 'BOS', 'Boston Fleet'),
            # Week 2: Only VAN & NY play (BOS & SEA have 0 games!)
            make_game('2', date(2026, 12, 12), 12, '9', 'VAN', 'Vancouver Goldeneyes', '4', 'NY', 'New York Sirens'),
        ]
        now_w1 = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_w1)

        with patch('fantasy_pwhl.TU.now', return_value=now_w1):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '101')  # Bilka (SEA)

        with patch('fantasy_pwhl.TU.now', return_value=TU.combine_in_tz(date(2026, 12, 5), time(11, 0))):
            run_coro_sync(mgr.lockPendingWeek('2026-12-04'))

        # Bilka carries over to Week 2, pending view displays 0-game warning
        pending_msg = mgr.format_pending_message(1001)
        self.assertIn('Hannah Bilka', pending_msg)
        self.assertIn('⚠️ No games next week', pending_msg)

        # Thursday warning pings Alice about both 0-game player and empty slots
        self.channel.sent_messages.clear()
        run_coro_sync(mgr.sendThursdayPreLockWarnings())
        self.assertEqual(len(self.channel.sent_messages), 1)
        warn_msg = self.channel.sent_messages[0]
        self.assertIn('<@1001>', warn_msg)
        self.assertIn('Hannah Bilka (SEA) has 0 games', warn_msg)
        self.assertIn('empty', warn_msg)

    # -----------------------------------------------------------------------
    # Journey 8: Weekly Tiebreaker (1st scorer, 2nd scorer, and True Tie)
    # -----------------------------------------------------------------------
    def test_weekly_tiebreakers_and_true_tie(self):
        players = make_sample_players()
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)
        mgr.register_user(1001, 'Alice', 555)
        mgr.register_user(1002, 'Bob', 555)

        week = mgr.weeks['2026-12-04']
        week['status'] = 'active'

        # Case A: Both total 15.0; Alice has [10, 5, 0, 0, 0, 0], Bob has [8, 7, 0, 0, 0, 0] -> Alice wins TB
        week['lineups'] = {
            '1001': {'forwards': ['101', '102'], 'defense': [], 'goalie': []},
            '1002': {'forwards': ['103', '104'], 'defense': [], 'goalie': []},
        }
        week['games'] = {
            '1': {
                'game_id': '1', 'date_pt': '2026-12-05', 'start_pt_iso': schedule[0]['start_pt_iso'],
                'away_code': 'SEA', 'home_code': 'VAN', 'is_final': True,
                'player_scores': {'101': 10.0, '102': 5.0, '103': 8.0, '104': 7.0},
                'player_breakdowns': {}, 'player_stats': {},
            }
        }
        res_a = mgr.compute_week_result(week)
        self.assertEqual(res_a['winner_user_id'], '1001')
        self.assertTrue(res_a['tiebreaker_used'])
        self.assertFalse(res_a['is_tie'])

        # Case B: Same top scorer (10.0), Bob's 2nd scorer (4.0) beats Alice's 2nd scorer (3.0) (both total 15.0)
        week['lineups'] = {
            '1001': {'forwards': ['101', '102', '105'], 'defense': [], 'goalie': []},
            '1002': {'forwards': ['101', '103', '104'], 'defense': [], 'goalie': []},
        }
        week['games']['1']['player_scores'] = {'101': 10.0, '102': 3.0, '105': 2.0, '103': 4.0, '104': 1.0}
        res_b = mgr.compute_week_result(week)
        self.assertEqual(res_b['winner_user_id'], '1002')
        self.assertTrue(res_b['tiebreaker_used'])

        # Case C: Identical sorted slot scores -> True Tie!
        week['games']['1']['player_scores'] = {'101': 10.0, '102': 3.0, '105': 2.0, '103': 2.0, '104': 3.0}
        res_c = mgr.compute_week_result(week)
        self.assertTrue(res_c['is_tie'])
        self.assertIsNone(res_c['winner_user_id'])

    # -----------------------------------------------------------------------
    # Journey 9: Friday Recap + Stat Correction Repost on Finalized Week
    # -----------------------------------------------------------------------
    def test_friday_finalization_and_stat_correction_repost(self):
        players = make_sample_players()
        g1 = make_game('10', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True)
        g2 = make_game('20', date(2026, 12, 12), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=False)

        summary_initial = {
            'game_id': '10',
            'skaters': {
                '101': {'player_id': '101', 'name': 'Hannah Bilka', 'team_id': '8', 'team_code': 'SEA', 'position_group': 'F', 'goals': 1, 'assists': 0, 'ppp': 0, 'shp': 0, 'shots': 2, 'blocked_shots': 0, 'hits': 0},
                '103': {'player_id': '103', 'name': 'Sarah Nurse', 'team_id': '9', 'team_code': 'VAN', 'position_group': 'F', 'goals': 1, 'assists': 1, 'ppp': 0, 'shp': 0, 'shots': 2, 'blocked_shots': 0, 'hits': 0},
            },
            'goalies': {},
        }
        api = FakeApi(players, [g1, g2], summaries={'10': summary_initial})
        now_w1 = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(api, now_dt=now_w1)

        with patch('fantasy_pwhl.TU.now', return_value=now_w1):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '101')  # Bilka: 3.8 pts
            mgr.add_player(1002, '103')  # Nurse: 5.8 pts

        run_coro_sync(mgr.lockPendingWeek('2026-12-04'))
        mgr.sync_completed_games_sync(week_keys=['2026-12-04'])

        # Friday Dec 11 8:00 AM PT -> finalize Week 1 & post recap with caveat + Week 2 lock time
        self.channel.sent_messages.clear()
        fri_8am = TU.combine_in_tz(date(2026, 12, 11), time(8, 0))
        run_coro_sync(mgr.finalizeActiveWeek(now=fri_8am))
        self.assertEqual(mgr.weeks['2026-12-04']['status'], 'finalized')
        self.assertEqual(mgr.weeks['2026-12-04']['result']['winner_user_id'], '1002')
        recap = self.channel.sent_messages[0]
        self.assertIn('stat corrections may still occur', recap)
        self.assertIn('Next Roster Lock (Week 2)', recap)

        # Stat correction 1: Bilka gets +1 shot (+0.4 -> 4.2 vs 5.8; winner does NOT change, still reposts!)
        summary_corr1 = {
            'game_id': '10',
            'skaters': {
                '101': {'player_id': '101', 'name': 'Hannah Bilka', 'team_id': '8', 'team_code': 'SEA', 'position_group': 'F', 'goals': 1, 'assists': 0, 'ppp': 0, 'shp': 0, 'shots': 3, 'blocked_shots': 0, 'hits': 0},
                '103': {'player_id': '103', 'name': 'Sarah Nurse', 'team_id': '9', 'team_code': 'VAN', 'position_group': 'F', 'goals': 1, 'assists': 1, 'ppp': 0, 'shp': 0, 'shots': 2, 'blocked_shots': 0, 'hits': 0},
            },
            'goalies': {},
        }
        api.summaries['10'] = summary_corr1
        notices1 = mgr.sync_completed_games_sync()
        self.assertEqual(len(notices1), 1)
        self.assertEqual(notices1[0]['new_result']['winner_user_id'], '1002')
        msg1 = mgr.format_stat_correction_message(notices1[0])
        self.assertIn('Stat Correction Update', msg1)
        self.assertIn('3.8', msg1)
        self.assertIn('4.2', msg1)
        self.assertNotIn('changed the matchup outcome', msg1)

        # Stat correction 2: Bilka gets +1 goal (+3.0 -> 7.2 vs 5.8; flips winner to Alice!)
        summary_corr2 = {
            'game_id': '10',
            'skaters': {
                '101': {'player_id': '101', 'name': 'Hannah Bilka', 'team_id': '8', 'team_code': 'SEA', 'position_group': 'F', 'goals': 2, 'assists': 0, 'ppp': 0, 'shp': 0, 'shots': 3, 'blocked_shots': 0, 'hits': 0},
                '103': {'player_id': '103', 'name': 'Sarah Nurse', 'team_id': '9', 'team_code': 'VAN', 'position_group': 'F', 'goals': 1, 'assists': 1, 'ppp': 0, 'shp': 0, 'shots': 2, 'blocked_shots': 0, 'hits': 0},
            },
            'goalies': {},
        }
        api.summaries['10'] = summary_corr2
        notices2 = mgr.sync_completed_games_sync()
        self.assertEqual(len(notices2), 1)
        self.assertEqual(mgr.weeks['2026-12-04']['result']['winner_user_id'], '1001')
        msg2 = mgr.format_stat_correction_message(notices2[0])
        self.assertIn('changed the matchup outcome', msg2)
        self.assertIn('**Alice**: **1-0-0**', mgr.format_standings_message())

    # -----------------------------------------------------------------------
    # Journey 10: Versioned Scoring Mid-Season Change (Immutable Past Weeks)
    # -----------------------------------------------------------------------
    def test_versioned_scoring_preserves_historical_weeks(self):
        def score_skater_v2(stats):
            g = int(stats.get('goals', 0))
            return round(g * 10.0, 2), f'{g}G(v2)'

        versions = [
            FP.ScoringVersion(
                version_id='v1', name='v1', description='v1 desc',
                effective_start_date='2026-12-01', effective_end_date='2026-12-10',
                score_skater_fn=FP._score_skater_v1, score_goalie_fn=FP._score_goalie_v1,
            ),
            FP.ScoringVersion(
                version_id='v2', name='v2', description='v2 desc',
                effective_start_date='2026-12-11', effective_end_date=None,
                score_skater_fn=score_skater_v2, score_goalie_fn=FP._score_goalie_v1,
            ),
        ]

        players = make_sample_players()
        g1 = make_game('10', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True)
        g2 = make_game('20', date(2026, 12, 12), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True)
        one_goal_summary = {
            'game_id': '10',
            'skaters': {
                '101': {'player_id': '101', 'name': 'Hannah Bilka', 'team_id': '8', 'team_code': 'SEA', 'position_group': 'F', 'goals': 1, 'assists': 0, 'ppp': 0, 'shp': 0, 'shots': 0, 'blocked_shots': 0, 'hits': 0},
            },
            'goalies': {},
        }
        api = FakeApi(players, [g1, g2], summaries={'10': one_goal_summary, '20': dict(one_goal_summary, game_id='20')})
        now_w1 = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(api, now_dt=now_w1, scoring_versions=versions)

        with patch('fantasy_pwhl.TU.now', return_value=now_w1):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '101')

        # Week 1 uses v1 (1 goal = 3.0 pts)
        run_coro_sync(mgr.lockPendingWeek('2026-12-04'))
        mgr.sync_completed_games_sync(week_keys=['2026-12-04'])
        run_coro_sync(mgr.finalizeActiveWeek(now=TU.combine_in_tz(date(2026, 12, 11), time(8, 0))))
        self.assertEqual(mgr.weeks['2026-12-04']['scoring_version_id'], 'v1')
        self.assertEqual(mgr.weeks['2026-12-04']['result']['totals']['1001'], 3.0)

        # Week 2 uses v2 (1 goal = 10.0 pts), while Week 1 stays 3.0 even when re-synced!
        run_coro_sync(mgr.lockPendingWeek('2026-12-11'))
        mgr.sync_completed_games_sync(week_keys=['2026-12-04', '2026-12-11'])
        self.assertEqual(mgr.weeks['2026-12-11']['scoring_version_id'], 'v2')
        self.assertEqual(mgr.compute_week_result(mgr.weeks['2026-12-11'])['totals']['1001'], 10.0)
        self.assertEqual(mgr.weeks['2026-12-04']['result']['totals']['1001'], 3.0)

    # -----------------------------------------------------------------------
    # Journey 11: Leaders Pagination (20/page, Score Desc Then Alpha) & Restart Persistence
    # -----------------------------------------------------------------------
    def test_leaders_pagination_sorting_and_restart_persistence(self):
        players = {}
        skater_stats = {}
        # Create 25 players; players 1..3 tie at 5.0 to test alphabetical secondary sort
        names = ['Zoe Zeta', 'Amy Alpha', 'Maya Mid'] + [f'Player {i:02d}' for i in range(4, 26)]
        for idx, nm in enumerate(names, start=1):
            pid = str(500 + idx)
            players[pid] = {
                'player_id': pid, 'name': nm, 'team_id': '8', 'team_code': 'SEA',
                'position_group': 'F' if idx <= 22 else 'D', 'position_detail': 'C', 'jersey_number': str(idx),
            }
            score_goals = 5 if idx <= 3 else (1 if idx == 4 else 0)
            skater_stats[pid] = {
                'player_id': pid, 'name': nm, 'team_id': '8', 'team_code': 'SEA',
                'position_group': 'F' if idx <= 22 else 'D',
                'goals': score_goals, 'assists': 0, 'ppp': 0, 'shp': 0, 'shots': 0, 'blocked_shots': 0, 'hits': 0,
            }

        g1 = make_game('10', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes', is_final=True)
        api = FakeApi(players, [g1], summaries={'10': {'game_id': '10', 'skaters': skater_stats, 'goalies': {}}})
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(api, now_dt=now_dt)

        with patch('fantasy_pwhl.TU.now', return_value=now_dt):
            mgr.register_user(1001, 'Alice', 555)
            mgr.register_user(1002, 'Bob', 555)
            mgr.add_player(1001, '501')

        run_coro_sync(mgr.lockPendingWeek('2026-12-04'))
        mgr.sync_completed_games_sync(week_keys=['2026-12-04'])

        p1 = mgr.format_leaders_message(week_key='2026-12-04', page=1)
        p2 = mgr.format_leaders_message(week_key='2026-12-04', page=2)
        self.assertIn('Page 1/2', p1)
        self.assertIn('Page 2/2', p2)
        # Tied at 15 pts -> Amy Alpha before Maya Mid before Zoe Zeta
        self.assertLess(p1.index('Amy Alpha'), p1.index('Maya Mid'))
        self.assertLess(p1.index('Maya Mid'), p1.index('Zoe Zeta'))
        # 20 entries on page 1, 5 entries on page 2
        self.assertEqual(len([l for l in p1.splitlines() if l[0].isdigit()]), 20)
        self.assertEqual(len([l for l in p2.splitlines() if l[0].isdigit()]), 5)

        # Position filter (D only -> 3 defenders)
        d_only = mgr.format_leaders_message(week_key='2026-12-04', position='D', page=1)
        self.assertEqual(len([l for l in d_only.splitlines() if l[0].isdigit()]), 3)

        # Simulate bot restart -> reload from state & cache JSON files
        ec2 = EC.EventCalendar(self.client)
        mgr_reloaded = FP.FantasyPwhlManager(
            discord_client=self.client,
            event_calendar=ec2,
            state_fname=self.state_path,
            player_cache_fname=self.cache_path,
            api_module=api,
        )
        self.assertEqual(mgr_reloaded.channel_id, 555)
        self.assertEqual(set(mgr_reloaded.users.keys()), {'1001', '1002'})
        self.assertEqual(mgr_reloaded.weeks['2026-12-04']['lineups']['1001']['forwards'], ['501'])
        self.assertEqual(len(mgr_reloaded.players), 25)

    # -----------------------------------------------------------------------
    # Journey 12: Pre-Season Roster Fallback & Discord CommandTree Registration
    # -----------------------------------------------------------------------
    def test_preseason_fallback_and_command_tree_registration(self):
        # Test pwhl_api.fetch_all_rosters falls back to preseason when regular season has 0 players
        fake_seasons = [
            {'season_id': '11', 'season_name': '2026-27 Regular Season', 'career': '1', 'playoff': '0', 'start_date': '2026-12-04', 'end_date': '2027-04-19'},
            {'season_id': '10', 'season_name': '2026-27 Pre-Season', 'career': '0', 'playoff': '0', 'start_date': '2026-10-01', 'end_date': '2026-11-30'},
        ]
        fake_teams = [{'id': '1', 'code': 'BOS', 'name': 'Boston Fleet'}]

        def fake_roster(tid, sid, team_code=''):
            if sid == '11':
                return []
            return [{'player_id': '18', 'name': 'Sophie Shirley', 'team_id': '1', 'team_code': 'BOS', 'position_group': 'F', 'position_detail': 'RW', 'jersey_number': '9'}]

        with patch('pwhl_api.fetch_seasons', return_value=fake_seasons), \
             patch('pwhl_api.fetch_teams', return_value=fake_teams), \
             patch('pwhl_api.fetch_team_roster', side_effect=fake_roster):
            players, meta = pwhl_api.fetch_all_rosters(today_date=date(2026, 11, 30))

        self.assertTrue(meta['used_preseason_fallback'])
        self.assertEqual(meta['season_id'], '11')
        self.assertEqual(meta['roster_season_id'], '10')
        self.assertIn('18', players)

        # Verify all 11 /fantasy commands register cleanly on a real Discord CommandTree
        dummy_client = discord.Client(intents=discord.Intents.default())
        tree = app_commands.CommandTree(dummy_client)
        ec_cmd = EC.EventCalendar(dummy_client)
        mgr = FP.FantasyPwhlManager(
            discord_client=dummy_client,
            event_calendar=ec_cmd,
            state_fname=self.state_path,
            player_cache_fname=self.cache_path,
            api_module=FakeApi({}, []),
        )
        for grp in mgr.getDiscordCommands():
            tree.add_command(grp)

        fantasy_grp = tree.get_command('fantasy')
        self.assertIsNotNone(fantasy_grp)
        names = {c.name for c in fantasy_grp.commands}
        self.assertEqual(
            names,
            {
                'register', 'add-player', 'remove-player', 'swap-player',
                'lineup', 'pending', 'matchup', 'leaders', 'player', 'schedule',
                'roster', 'standings', 'rules', 'refresh-cache',
            },
        )
        # Every /fantasy command must expose an optional `visible` flag defaulting to False
        for cmd in fantasy_grp.commands:
            self.assertIn('visible', cmd._params, f'Command {cmd.name} missing visible param')
            vis_param = cmd._params['visible']
            self.assertFalse(vis_param.required, f'Command {cmd.name} visible param should be optional')
            self.assertIs(vis_param.default, False, f'Command {cmd.name} visible default should be False')

    # -----------------------------------------------------------------------
    # Journey 13: Pending Week Schedule (Overall + Per-Team Filtering)
    # -----------------------------------------------------------------------
    def test_pending_week_schedule_overall_and_per_team(self):
        players = make_sample_players()
        schedule = [
            make_game(
                '1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes',
                venue='Pacific Coliseum | Vancouver',
            ),
            make_game(
                '2', date(2026, 12, 8), 16, '1', 'BOS', 'Boston Fleet', '8', 'SEA', 'Seattle Torrent',
                venue='Ball Arena | Denver',
            ),
            make_game(
                '3', date(2026, 12, 9), 19, '9', 'VAN', 'Vancouver Goldeneyes', '1', 'BOS', 'Boston Fleet',
                venue='Agganis Arena | Boston',
            ),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)

        # Overall schedule includes all games, Takeover note, lock time, and games-per-team counts
        overall = mgr.format_pending_schedule_message()
        self.assertIn('Week 1 Schedule', overall)
        self.assertIn('Roster lock:', overall)
        self.assertIn('Seattle Torrent @ Vancouver Goldeneyes', overall)
        self.assertIn('Boston Fleet @ Seattle Torrent** (in Denver)', overall)
        self.assertIn('**2 games:** BOS, SEA, VAN', overall)
        self.assertIn('**0 games:**', overall)
        self.assertIn('NY', overall)

        # Per-team schedule for Seattle (2 games)
        sea_sched = mgr.format_pending_schedule_message(team_key='seattle')
        self.assertIn('Seattle Torrent Week 1 Schedule', sea_sched)
        self.assertIn('2 games scheduled', sea_sched)
        self.assertIn('@ Vancouver Goldeneyes', sea_sched)
        self.assertIn('vs Boston Fleet (in Denver)', sea_sched)
        self.assertNotIn('Vancouver Goldeneyes @ Boston Fleet', sea_sched)

        # Per-team schedule for New York (0 games)
        ny_sched = mgr.format_pending_schedule_message(team_key='new_york')
        self.assertIn('New York Sirens', ny_sched)
        self.assertIn('0 games', ny_sched)

    # -----------------------------------------------------------------------
    # Journey 14: Per-Team Roster Lookup (Grouped by Position + User Tags)
    # -----------------------------------------------------------------------
    def test_team_roster_lookup(self):
        players = make_sample_players()
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 3), time(10, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)

        with patch('fantasy_pwhl.TU.now', return_value=now_dt):
            mgr.register_user(1001, 'Alice', 555)
            mgr.add_player(1001, '101')  # Hannah Bilka (SEA)

        roster_msg = mgr.format_team_roster_message('seattle', user_id=1001)
        self.assertIn('Seattle Torrent Roster (4 players)', roster_msg)
        self.assertIn('**Forwards (2):**', roster_msg)
        self.assertIn('**Defense (1):**', roster_msg)
        self.assertIn('**Goalies (1):**', roster_msg)
        self.assertIn('**Hannah Bilka** (LW) _[in pending]_', roster_msg)
        self.assertIn('**Hilary Knight** (RW)', roster_msg)
        self.assertIn('**Cayla Barnes** (RD)', roster_msg)
        self.assertIn('**Kristen Campbell** (G)', roster_msg)
        self.assertNotIn('Aerin Frankel', roster_msg)

    # -----------------------------------------------------------------------
    # Journey 15: Name/Accent Resolution, Autocomplete Normalization & Cold Start
    # -----------------------------------------------------------------------
    def test_name_and_accent_resolution_and_autocomplete(self):
        players = make_sample_players()
        # Use authentic accented name for Alina Müller
        players['104']['name'] = 'Alina Müller'
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '1', 'BOS', 'Boston Fleet'),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 4), time(20, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)

        with patch('fantasy_pwhl.TU.now', return_value=now_dt):
            mgr.register_user(1001, 'Alice', 555)

            # Accent-insensitive autocomplete matches 'Alina Müller' when typing 'alina muller'
            ac_matches = mgr.get_add_autocomplete_candidates(1001, query='alina muller')
            self.assertEqual([p['player_id'] for p in ac_matches], ['104'])

            # Add player by unaccented name (user hits Enter without clicking autocomplete)
            ok_accent, msg_accent = mgr.add_player(1001, 'Alina Muller')
            self.assertTrue(ok_accent, msg_accent)
            self.assertIn('104', mgr.weeks['2026-12-04']['lineups']['1001']['forwards'])

            # Add player by formatted autocomplete label
            ok_label, msg_label = mgr.add_player(1001, 'Hilary Knight (SEA) [F]')
            self.assertTrue(ok_label, msg_label)
            self.assertIn('102', mgr.weeks['2026-12-04']['lineups']['1001']['forwards'])

            # Lookup player by name works
            lookup_msg = mgr.format_player_lookup_message(1001, 'alina muller')
            self.assertIn('Alina Müller', lookup_msg)

            # Swap and remove by name work
            ok_swap, msg_swap = mgr.swap_player(1001, 'Alina Muller', 'Hannah Bilka')
            self.assertTrue(ok_swap, msg_swap)
            self.assertIn('101', mgr.weeks['2026-12-04']['lineups']['1001']['forwards'])
            self.assertNotIn('104', mgr.weeks['2026-12-04']['lineups']['1001']['forwards'])

            ok_rm, msg_rm = mgr.remove_player(1001, 'hilary knight')
            self.assertTrue(ok_rm, msg_rm)
            self.assertNotIn('102', mgr.weeks['2026-12-04']['lineups']['1001']['forwards'])

    def test_cold_start_friday_registration_and_eligible_cache_sync(self):
        players = make_sample_players()
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
            make_game('2', date(2026, 12, 12), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
        ]
        fri_evening = TU.combine_in_tz(date(2026, 12, 4), time(20, 0))
        api = FakeApi(players, schedule)

        # Cold start: no state file, no cache file -> startup refresh queued even before registration
        mgr = FP.FantasyPwhlManager(
            discord_client=self.client,
            event_calendar=self.ec,
            state_fname=self.state_path,
            player_cache_fname=self.cache_path,
            api_module=api,
        )
        self.assertTrue(mgr._startup_refresh_queued)

        with patch('fantasy_pwhl.TU.now', return_value=fri_evening), \
             patch('fantasy_pwhl.TU.today', return_value=fri_evening.date()):
            # Registering before schedule loads must NOT create a bogus Dec 11 week skipping Dec 4
            ok, _ = mgr.register_user(1001, 'Alice', 555)
            self.assertTrue(ok)
            self.assertEqual(mgr.weeks, {})

            # Once cache refreshes, Week 1 (2026-12-04) is created and eligible cache is populated
            mgr.refresh_rosters_and_schedule_sync(today_date=fri_evening.date())
            self.assertIn('2026-12-04', mgr.weeks)
            self.assertNotIn('2026-12-11', mgr.weeks)
            self.assertEqual(mgr.get_pending_week_key(), '2026-12-04')
            cands = mgr.get_add_autocomplete_candidates(1001)
            self.assertTrue(any(p['player_id'] == '101' for p in cands))

    def test_fetch_all_rosters_retries_and_survives_single_team_failure(self):
        fake_seasons = [
            {'season_id': '11', 'season_name': '2026-27 Regular Season', 'career': '1', 'playoff': '0', 'start_date': '2026-12-04', 'end_date': '2027-04-19'},
        ]
        fake_teams = [
            {'id': '1', 'code': 'BOS', 'name': 'Boston Fleet'},
            {'id': '8', 'code': 'SEA', 'name': 'Seattle Torrent'},
        ]
        calls = {'1': 0, '8': 0}

        def flaky_roster(tid, sid, team_code=''):
            calls[tid] += 1
            if tid == '1' and calls[tid] == 1:
                raise TimeoutError('transient timeout')
            if tid == '8':
                raise TimeoutError('persistent timeout')
            return [{'player_id': '18', 'name': 'Sophie Shirley', 'team_id': '1', 'team_code': 'BOS', 'position_group': 'F', 'position_detail': 'RW', 'jersey_number': '9'}]

        with patch('pwhl_api.fetch_seasons', return_value=fake_seasons), \
             patch('pwhl_api.fetch_teams', return_value=fake_teams), \
             patch('pwhl_api.fetch_team_roster', side_effect=flaky_roster):
            players, meta = pwhl_api.fetch_all_rosters(today_date=date(2026, 12, 4))

        self.assertIn('18', players)
        self.assertEqual(meta['failed_teams'], ['8'])
        self.assertEqual(calls['1'], 2)
        self.assertEqual(calls['8'], 2)

    # -----------------------------------------------------------------------
    # Journey 16: Ephemeral Default + Optional Visible Flag & /fantasy refresh-cache
    # -----------------------------------------------------------------------
    def test_ephemeral_default_visible_flag_and_refresh_cache_command(self):
        players = make_sample_players()
        schedule = [
            make_game('1', date(2026, 12, 5), 12, '8', 'SEA', 'Seattle Torrent', '9', 'VAN', 'Vancouver Goldeneyes'),
        ]
        now_dt = TU.combine_in_tz(date(2026, 12, 4), time(20, 0))
        mgr = self._create_manager(FakeApi(players, schedule), now_dt=now_dt)
        grp = mgr.getDiscordCommands()[0]

        def make_fake_interaction(user_id=1001, channel_id=555):
            sent = []
            followups = []
            deferred = []

            class FakeResponse:
                async def send_message(self, content, *, ephemeral=False):
                    sent.append((content, ephemeral))

                async def defer(self, *, ephemeral=False):
                    deferred.append(ephemeral)

            class FakeFollowup:
                async def send(self, content, *, ephemeral=False):
                    followups.append((content, ephemeral))

            inter = MagicMock()
            inter.user = MagicMock(id=user_id, display_name='Alice')
            inter.channel_id = channel_id
            inter.response = FakeResponse()
            inter.followup = FakeFollowup()
            return inter, sent, followups, deferred

        # 1) Regular command defaults to ephemeral=True; visible=True sends ephemeral=False
        inter_priv, sent_priv, _, _ = make_fake_interaction()
        run_coro_sync(grp.standings.callback(grp, inter_priv))
        self.assertEqual(len(sent_priv), 1)
        self.assertTrue(sent_priv[0][1])

        inter_pub, sent_pub, _, _ = make_fake_interaction()
        run_coro_sync(grp.standings.callback(grp, inter_pub, visible=True))
        self.assertEqual(len(sent_pub), 1)
        self.assertFalse(sent_pub[0][1])

        # 2) Cache status message lists per-team counts by position and does NOT list player names
        status_msg = mgr.format_cache_status_message()
        self.assertIn('Cached Players: **14** across **4** teams (6 F, 4 D, 4 G)', status_msg)
        self.assertIn('BOS', status_msg)
        self.assertIn('SEA', status_msg)
        self.assertIn('VAN', status_msg)
        self.assertIn('NY', status_msg)
        self.assertNotIn('Hannah Bilka', status_msg)
        self.assertNotIn('Hilary Knight', status_msg)

        # 3) /fantasy refresh-cache returns early, then background task sends cache summary follow-up
        inter_rc, sent_rc, followups_rc, _ = make_fake_interaction()
        spawned_coros = []

        class FakeTask:
            def add_done_callback(self, cb):
                pass

        def fake_create_task(coro):
            # Initial "started" message must already have been sent before background task is created
            self.assertEqual(len(sent_rc), 1)
            spawned_coros.append(coro)
            return FakeTask()

        async def fake_refresh(today_date=None):
            mgr.refresh_rosters_and_schedule_sync(today_date=now_dt.date())

        with patch('fantasy_pwhl.asyncio.create_task', side_effect=fake_create_task), \
             patch.object(mgr, 'refresh_rosters_and_schedule', side_effect=fake_refresh), \
             patch('fantasy_pwhl.TU.now', return_value=now_dt):
            run_coro_sync(grp.refresh_cache.callback(grp, inter_rc, visible=False))
            # Returned early before follow-up was sent
            self.assertEqual(len(sent_rc), 1)
            self.assertIn('Started refreshing', sent_rc[0][0])
            self.assertTrue(sent_rc[0][1])  # ephemeral=True by default
            self.assertEqual(len(followups_rc), 0)
            self.assertEqual(len(spawned_coros), 1)

            # Now drive the background task to completion
            run_coro_sync(spawned_coros[0])
            self.assertEqual(len(followups_rc), 1)
            summary_text, followup_eph = followups_rc[0]
            self.assertTrue(followup_eph)  # matches ephemeral=True
            self.assertIn('Cache Refresh Complete', summary_text)
            self.assertIn('SEA', summary_text)
            self.assertNotIn('Hannah Bilka', summary_text)

        # 4) /fantasy refresh-cache with visible=True makes both messages public
        inter_rc_pub, sent_rc_pub, followups_rc_pub, _ = make_fake_interaction()
        spawned_pub = []

        def fake_create_task_pub(coro):
            spawned_pub.append(coro)
            return FakeTask()

        with patch('fantasy_pwhl.asyncio.create_task', side_effect=fake_create_task_pub), \
             patch.object(mgr, 'refresh_rosters_and_schedule', side_effect=fake_refresh), \
             patch('fantasy_pwhl.TU.now', return_value=now_dt):
            run_coro_sync(grp.refresh_cache.callback(grp, inter_rc_pub, visible=True))
            self.assertFalse(sent_rc_pub[0][1])
            run_coro_sync(spawned_pub[0])
            self.assertFalse(followups_rc_pub[0][1])


if __name__ == '__main__':
    unittest.main(verbosity=2)
