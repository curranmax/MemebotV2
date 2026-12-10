import asyncio
import os
import pickle
import sys
import types

# Add workspace directory to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from discord import app_commands
import ow_tracker
from ow_tracker import (
    TANK,
    DPS,
    SUPPORT,
    HEROES,
    MODE_5V5_RQ,
    MODE_6V6_RQ,
    MODE_6V6_OQ,
    DEFAULT_COMP_MODE,
    OverwatchGame,
    OverwatchTracker,
    OverwatchTrackerManager,
    OwTrackerDiscordCommands,
)


class FakeResponse:
    def __init__(self):
        self.messages = []

    async def send_message(self, content, ephemeral=False):
        self.messages.append((content, ephemeral))


class FakeInteraction:
    def __init__(self, user_id):
        self.user = types.SimpleNamespace(id=user_id)
        self.response = FakeResponse()


def test_default_mode_and_legacy_migration():
    print("Running test_default_mode_and_legacy_migration...")
    test_fname = "scratch/test_comp_modes_migration.pickle"
    if os.path.exists(test_fname):
        os.remove(test_fname)

    # Create a tracker and strip mode/comp_mode to simulate pre-change pickled data
    old_tracker = OverwatchTracker()
    old_tracker.season = 15
    legacy_game = OverwatchGame(OverwatchGame.WIN, "King's Row", "Reinhardt", 1.0, 15)
    del legacy_game.mode
    del old_tracker.comp_mode

    # Before migration, getters should still treat legacy data as 5v5 Role Queue
    assert legacy_game.getMode() == MODE_5V5_RQ
    assert legacy_game.isRoleQueue() is True
    assert legacy_game.isOpenQueue() is False
    assert old_tracker.getCompMode() == MODE_5V5_RQ
    assert "Mode   --> 5v5 Role Queue" in legacy_game.msgStr()

    old_tracker.games.append(legacy_game)
    old_tracker.selected_game = legacy_game
    old_tracker.weekly_tracker.addGame(legacy_game)

    with open(test_fname, "wb") as f:
        pickle.dump({101: old_tracker}, f)

    manager = OverwatchTrackerManager(ow_tracker_fname=test_fname)
    loaded_tracker = manager.overwatch_trackers[101]
    assert loaded_tracker.comp_mode == MODE_5V5_RQ
    assert loaded_tracker.games[0].mode == MODE_5V5_RQ
    assert loaded_tracker.selected_game.mode == MODE_5V5_RQ
    assert loaded_tracker.weekly_tracker.current_week.games[0].mode == MODE_5V5_RQ

    if os.path.exists(test_fname):
        os.remove(test_fname)
    print("test_default_mode_and_legacy_migration passed!")


def test_open_queue_majority_role_and_tiebreakers():
    print("Running test_open_queue_majority_role_and_tiebreakers...")
    # Clear majority by single hero
    g = OverwatchGame(OverwatchGame.WIN, "King's Row", "Reinhardt", 0.3, 15, mode=MODE_6V6_OQ)
    assert g.role == TANK
    g.heroes.append(("Ana", 0.7))
    g.updateRole()
    assert g.role == SUPPORT

    # Clear majority by summing two heroes of the same role
    g2 = OverwatchGame(OverwatchGame.WIN, "King's Row", "Reinhardt", 0.3, 15, mode=MODE_6V6_OQ)
    g2.heroes.append(("Ana", 0.4))
    g2.heroes.append(("D.Va", 0.3))
    g2.updateRole()
    assert g2.role == TANK

    # Tie: Tank vs DPS -> Tank
    g_td = OverwatchGame(OverwatchGame.WIN, "King's Row", "Tracer", 0.5, 15, mode=MODE_6V6_OQ)
    g_td.heroes.append(("Reinhardt", 0.5))
    g_td.updateRole()
    assert g_td.role == TANK

    # Tie: DPS vs Support -> DPS
    g_ds = OverwatchGame(OverwatchGame.WIN, "King's Row", "Ana", 0.5, 15, mode=MODE_6V6_OQ)
    g_ds.heroes.append(("Tracer", 0.5))
    g_ds.updateRole()
    assert g_ds.role == DPS

    # Tie: Tank vs Support -> Tank
    g_ts = OverwatchGame(OverwatchGame.WIN, "King's Row", "Ana", 0.5, 15, mode=MODE_6V6_OQ)
    g_ts.heroes.append(("Reinhardt", 0.5))
    g_ts.updateRole()
    assert g_ts.role == TANK

    # 3-way tie: Tank vs DPS vs Support -> Tank
    g_all = OverwatchGame(OverwatchGame.WIN, "King's Row", "Ana", 0.33, 15, mode=MODE_6V6_OQ)
    g_all.heroes.append(("Tracer", 0.33))
    g_all.heroes.append(("Reinhardt", 0.33))
    g_all.updateRole()
    assert g_all.role == TANK

    # Floating-point sum tie: 0.1 + 0.2 == 0.30000000000000004 vs 0.3
    # DPS (0.3) vs Support (0.1 + 0.2) -> must tie and pick DPS, NOT Support!
    g_fp = OverwatchGame(OverwatchGame.WIN, "King's Row", "Tracer", 0.3, 15, mode=MODE_6V6_OQ)
    g_fp.heroes.append(("Ana", 0.1))
    g_fp.heroes.append(("Mercy", 0.2))
    g_fp.updateRole()
    assert g_fp.role == DPS, f"Expected DPS on float tie, got {g_fp.role}"

    # Tank (0.3) vs DPS (0.1 + 0.2) -> must tie and pick Tank!
    g_fp2 = OverwatchGame(OverwatchGame.WIN, "King's Row", "Reinhardt", 0.3, 15, mode=MODE_6V6_OQ)
    g_fp2.heroes.append(("Tracer", 0.1))
    g_fp2.heroes.append(("Genji", 0.2))
    g_fp2.updateRole()
    assert g_fp2.role == TANK, f"Expected Tank on float tie, got {g_fp2.role}"

    # Dynamic addHeroToSelectedGame updates role and weekly tracker counts
    tracker = OverwatchTracker()
    tracker.season = 15
    oq_game = OverwatchGame(OverwatchGame.WIN, "King's Row", "Ana", 0.4, 15, mode=MODE_6V6_OQ)
    tracker.addGame(oq_game)
    cw = tracker.weekly_tracker.getCurrentWeek()
    assert len(cw.getCompGames()) == 1
    assert len(cw.getSupportGames()) == 1
    assert len(cw.getDpsGames()) == 0
    assert len(cw.getTankGames()) == 0

    # Add Tracer 0.4 -> tie DPS vs Support -> DPS
    tracker.addHeroToSelectedGame("Tracer", 0.4)
    assert oq_game.role == DPS
    assert len(cw.getDpsGames()) == 1
    assert len(cw.getSupportGames()) == 0

    # Add Reinhardt 0.4 -> 3-way tie -> Tank
    tracker.addHeroToSelectedGame("Reinhardt", 0.4)
    assert oq_game.role == TANK
    assert len(cw.getTankGames()) == 1
    assert len(cw.getDpsGames()) == 0

    # Add Mercy 0.3 -> Support now 0.7 > 0.4 -> Support
    tracker.addHeroToSelectedGame("Mercy", 0.3)
    assert oq_game.role == SUPPORT
    assert len(cw.getSupportGames()) == 1
    assert len(cw.getTankGames()) == 0

    print("test_open_queue_majority_role_and_tiebreakers passed!")


async def test_autocomplete_and_discord_commands():
    print("Running test_autocomplete_and_discord_commands...")
    test_fname = "scratch/test_comp_modes_cmds.pickle"
    if os.path.exists(test_fname):
        os.remove(test_fname)

    manager = OverwatchTrackerManager(ow_tracker_fname=test_fname)
    cmds = OwTrackerDiscordCommands(manager)
    user_id = 42
    manager.updateSeason(user_id, 15)

    # 1. Default mode is 5v5 Role Queue
    inter = FakeInteraction(user_id)
    await cmds.update_mode.callback(cmds, inter)
    assert MODE_5V5_RQ in inter.response.messages[-1][0]

    # 2. Add a 5v5 RQ Tank win (uses default mode)
    inter = FakeInteraction(user_id)
    await cmds.add_win.callback(cmds, inter, "King's Row", "Reinhardt", 0.5)
    assert "Mode   --> 5v5 Role Queue" in inter.response.messages[-1][0]

    # Autocomplete for add-hero on 5v5 RQ Tank game: ONLY Tank heroes, Ana excluded
    choices_5v5_empty = await cmds.hero_autocomplete_with_role(inter, "")
    assert len(choices_5v5_empty) > 0
    assert all(HEROES[c.value] == TANK for c in choices_5v5_empty), \
        f"Expected only Tank heroes for 5v5 RQ, got {[c.value for c in choices_5v5_empty]}"
    choices_5v5_ana = await cmds.hero_autocomplete_with_role(inter, "Ana")
    assert all(HEROES[c.value] == TANK for c in choices_5v5_ana)
    assert "Ana" not in [c.value for c in choices_5v5_ana]

    # 3. Switch sticky mode to 6v6 Role Queue and add a Support loss
    inter = FakeInteraction(user_id)
    await cmds.update_mode.callback(
        cmds, inter, app_commands.Choice(name=MODE_6V6_RQ, value=MODE_6V6_RQ))
    assert MODE_6V6_RQ in inter.response.messages[-1][0]
    assert manager.getCompMode(user_id) == MODE_6V6_RQ

    inter = FakeInteraction(user_id)
    await cmds.add_loss.callback(cmds, inter, "Dorado", "Ana", 1.0)
    assert "Mode   --> 6v6 Role Queue" in inter.response.messages[-1][0]

    # Autocomplete for add-hero on 6v6 RQ Support game: ONLY Support heroes
    choices_6v6_rq = await cmds.hero_autocomplete_with_role(inter, "")
    assert len(choices_6v6_rq) > 0
    assert all(HEROES[c.value] == SUPPORT for c in choices_6v6_rq), \
        f"Expected only Support heroes for 6v6 RQ, got {[c.value for c in choices_6v6_rq]}"
    choices_6v6_rq_rein = await cmds.hero_autocomplete_with_role(inter, "Reinhardt")
    assert all(HEROES[c.value] == SUPPORT for c in choices_6v6_rq_rein)
    assert "Reinhardt" not in [c.value for c in choices_6v6_rq_rein]

    # 4. Override mode on add-draw to 6v6 Open Queue (sticky mode stays 6v6 RQ)
    inter = FakeInteraction(user_id)
    await cmds.add_draw.callback(
        cmds, inter, "Eichenwalde", "Reinhardt", 0.4,
        app_commands.Choice(name=MODE_6V6_OQ, value=MODE_6V6_OQ))
    assert "Mode   --> 6v6 Open Queue" in inter.response.messages[-1][0]
    assert manager.getCompMode(user_id) == MODE_6V6_RQ

    # Autocomplete for add-hero on 6v6 OQ Tank game: NOT filtered to Tank!
    choices_6v6_oq_ana = await cmds.hero_autocomplete_with_role(inter, "Ana")
    assert choices_6v6_oq_ana[0].value == "Ana", \
        f"Expected Ana as top choice for OQ autocomplete, got {[c.value for c in choices_6v6_oq_ana[:5]]}"
    choices_6v6_oq_tracer = await cmds.hero_autocomplete_with_role(inter, "Tracer")
    assert choices_6v6_oq_tracer[0].value == "Tracer"
    choices_6v6_oq_all = await cmds.hero_autocomplete_with_role(inter, "")
    roles_present = {HEROES[c.value] for c in choices_6v6_oq_all}
    assert len(roles_present) > 1, f"Expected multiple roles in OQ autocomplete, got {roles_present}"

    # Add Ana (0.6) to the 6v6 OQ game via add-hero -> role switches from Tank to Support
    inter = FakeInteraction(user_id)
    await cmds.add_hero.callback(cmds, inter, "Ana", 0.6)
    assert "Role   --> Support" in inter.response.messages[-1][0]
    assert "Mode   --> 6v6 Open Queue" in inter.response.messages[-1][0]

    # 5. Test list-recent-games unfiltered vs filtered (including real game_ind!)
    # Games in chronological order:
    # idx 3 (oldest): Game 3 -> 5v5 RQ, Win, King's Row, Reinhardt
    # idx 2:          Game 2 -> 6v6 RQ, Loss, Dorado, Ana
    # idx 1 (newest): Game 1 -> 6v6 OQ, Draw, Eichenwalde, Reinhardt(40%), Ana(60%) [Role: Support]
    inter = FakeInteraction(user_id)
    await cmds.list_recent_games.callback(cmds, inter, 10)
    msg_all = inter.response.messages[-1][0]
    assert "3 game(s)" in msg_all
    assert "Total -> 1-1-1" in msg_all
    assert "Tank  -> 1-0-0" in msg_all
    assert "Supp  -> 0-1-1" in msg_all
    assert "Game 1" in msg_all and "Game 2" in msg_all and "Game 3" in msg_all

    inter = FakeInteraction(user_id)
    await cmds.list_recent_games.callback(
        cmds, inter, 10, app_commands.Choice(name=MODE_5V5_RQ, value=MODE_5V5_RQ))
    msg_5v5 = inter.response.messages[-1][0]
    assert "1 5v5 Role Queue game(s)" in msg_5v5
    assert "Total -> 1-0-0" in msg_5v5
    assert "Game 3" in msg_5v5
    assert "Dorado" not in msg_5v5
    assert "Eichenwalde" not in msg_5v5

    # Selecting Game 3 via select-recent-game selects the 5v5 RQ King's Row game!
    selected = manager.selectGame(user_id, 3)
    assert selected.map == "King's Row" and selected.getMode() == MODE_5V5_RQ

    # 6. Test update-game changing mode on Game 1 (6v6 OQ -> 5v5 RQ and back)
    manager.selectGame(user_id, 1)
    inter = FakeInteraction(user_id)
    await cmds.update_game.callback(
        cmds, inter, mode=app_commands.Choice(name=MODE_5V5_RQ, value=MODE_5V5_RQ))
    # First hero was Reinhardt -> switching to Role Queue updates role to Tank
    assert "Mode   --> 5v5 Role Queue" in inter.response.messages[-1][0]
    assert "Role   --> Tank" in inter.response.messages[-1][0]

    # Switch back to 6v6 Open Queue -> majority hero Ana (0.6) makes role Support again
    inter = FakeInteraction(user_id)
    await cmds.update_game.callback(
        cmds, inter, mode=app_commands.Choice(name=MODE_6V6_OQ, value=MODE_6V6_OQ))
    assert "Mode   --> 6v6 Open Queue" in inter.response.messages[-1][0]
    assert "Role   --> Support" in inter.response.messages[-1][0]

    # 7. Test hero-usage-stats unfiltered vs filtered by mode
    inter = FakeInteraction(user_id)
    await cmds.hero_usage_stats.callback(cmds, inter)
    stats_all = inter.response.messages[-1][0]
    assert "Reinhardt -> GP 1.4" in stats_all
    assert "Ana -> GP 1.6" in stats_all

    inter = FakeInteraction(user_id)
    await cmds.hero_usage_stats.callback(
        cmds, inter, mode=app_commands.Choice(name=MODE_6V6_OQ, value=MODE_6V6_OQ))
    stats_oq = inter.response.messages[-1][0]
    assert "Hero usage stats (6v6 Open Queue):" in stats_oq
    assert "Reinhardt -> GP 0.4" in stats_oq
    assert "Ana -> GP 0.6" in stats_oq

    inter = FakeInteraction(user_id)
    await cmds.hero_usage_stats.callback(
        cmds, inter, mode=app_commands.Choice(name=MODE_6V6_RQ, value=MODE_6V6_RQ))
    stats_6v6_rq = inter.response.messages[-1][0]
    assert "Hero usage stats (6v6 Role Queue):" in stats_6v6_rq
    assert "Ana -> GP 1" in stats_6v6_rq
    assert "Reinhardt" not in stats_6v6_rq

    # Empty mode filter shouldn't crash
    user_empty = 999
    inter = FakeInteraction(user_empty)
    await cmds.hero_usage_stats.callback(
        cmds, inter, mode=app_commands.Choice(name=MODE_6V6_OQ, value=MODE_6V6_OQ))
    assert "No hero usage stats found for 6v6 Open Queue." in inter.response.messages[-1][0]

    # 8. Verify persistence across reload
    manager2 = OverwatchTrackerManager(ow_tracker_fname=test_fname)
    assert manager2.getCompMode(user_id) == MODE_6V6_RQ
    reloaded_games = manager2.getRecentGames(user_id, num_games=10)
    assert [g.getMode() for g in reloaded_games] == [MODE_5V5_RQ, MODE_6V6_RQ, MODE_6V6_OQ]
    assert reloaded_games[2].role == SUPPORT

    if os.path.exists(test_fname):
        os.remove(test_fname)
    print("test_autocomplete_and_discord_commands passed!")


if __name__ == "__main__":
    test_default_mode_and_legacy_migration()
    test_open_queue_majority_role_and_tiebreakers()
    asyncio.run(test_autocomplete_and_discord_commands())
    print("All comp mode tests passed successfully!")
