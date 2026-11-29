# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

WithYuTogether is a Discord bot (discord.py, slash commands) whose user-facing text and comments are in Traditional Chinese. Cogs cover tarot, horoscope, food picker, reminders, MapleStory (Nexon API), and Valorant (HenrikDev API).

## Running

```
pip install -r requirements.txt
python main.py
```

Run from the repo root: all paths (`config.json`, `data/...`, `./cogs`) are relative to the working directory. There is no test suite, linter, or build step.

`config.json` (gitignored) holds `token`, `test_token`, `nexon_api_key`, `valorant_api_key`, `activity_guild_id`. `main.py` reads `token`, or `test_token` with `python main.py test` (test mode puts runtime data in `data/test/` via `utils/runtime.data_path`); the API keys are read directly from `config.json` by `cogs/maple_cog.py` and `utils/valorant_api.py`.

## Architecture

- `main.py` auto-loads every `cogs/*.py` as an extension (each must define `async def setup(bot)`), then calls `bot.tree.sync()` globally on every startup. The default `help` command is removed in favor of `help_cog`. A cog that fails to load is logged and skipped, not fatal.
- **Persistence is mid-migration from JSON files to SQLite.**
  - `utils/db_manager.py` — `DatabaseManager` is a singleton over `data/with_you_together.db`; `init_db()` creates all tables (`CREATE TABLE IF NOT EXISTS`). Used by the town game and Valorant. Each call opens its own short-lived `sqlite3` connection with `row_factory = sqlite3.Row`.
  - Reminders (`data/reminders.json`) and tarot history (`data/tarot_users.json`) still use JSON files, even though the DB already has `reminders`/`users` tables meant to replace them.
  - Schema changes to existing tables must be applied as in-place migrations (see `ValorantCog.__lazy_init_db`, which uses `PRAGMA table_info` + `ALTER TABLE ADD COLUMN`), since `CREATE TABLE IF NOT EXISTS` won't alter an existing DB.
- **小鎮 (town)** — slow-life farming/mining game, `/小鎮` opens the game and `/小鎮說明` links to the guide site; everything else is buttons/selects. Full spec: `docs/town-spec.html`. The player-facing guide lives in the GitHub Pages repo (`../WithYuTogether_TRPG/index.html`, served at https://future-tens.github.io/WithYuTogether/); keep its numbers in sync with `data/town/*.json`.
  - Three layers: `utils/town_service.py` (pure rules: RNG, crop state machine, pricing; no Discord/DB), `utils/town_db.py` (`town_*` tables + all SQL), `cogs/town_cog.py` (command, rendering, interaction dispatch). Tunable numbers live in `data/town/*.json`.
  - Buttons/selects are `discord.ui.DynamicItem`s registered in `cog_load`, so they survive restarts. `custom_id` = `town:<action>:<owner_id>[:<arg>]` (selects use `townsel:`); `TownCog.on_action` dispatches on `action` and rejects non-owners except for visitor actions (`water`, `like`) and `pest`. Every click re-reads the DB and re-renders the page.
  - Each DB action runs in one `BEGIN IMMEDIATE` transaction (`TownDB.tx`) that checks and writes together, so double-clicks can't double-claim. Gold changes go through `_add_gold`/`_spend`, which also write `town_ledger` (the weekly-income leaderboard is computed from it).
  - All wallets/progress are keyed by `(guild_id, user_id)`. Times are UTC Unix seconds; day/week boundaries use fixed UTC+8 (`svc.TPE`), not `zoneinfo` (no tzdata on Windows).
  - Crop randomness (mutation, alternate mutation used if watered, pest time within the first `pest_window` of growth) is rolled at planting and stored, so refreshing can't reroll. Mine loot is rolled at collection. Harvested crops are inventory items `crop:<crop>:<mutation>:<price_pct>` so overripe/pest penalties survive until sold; ores are `ore:<id>`.
  - 任務牆 (quest board): 6 guild-shared slots in `town_quests` (latest row per slot is current; status open/done/expired). `TownCog.quest_loop` (every minute) and opening the board call `refresh_quests`, which fills empty/expired slots and done slots past the cooldown. Delivery is first-come-first-served inside one transaction. Achievements (`data/town/achievements.json`, each `{stat, count}`) are checked by `TownCog._achievement_notes` after every non-navigation action. Stats come from `TownDB._stats`: derived from existing tables where possible, otherwise counters in `town_stats` bumped via `_bump`. Earned achievements live in `town_achievements`; `town_players.title` holds the equipped one.
  - 工坊 (workshop) / 貿易商 (trader): recipes, slot upgrades, qualities and market range live in `data/town/workshop.json`. `town_players.workshop_slots` (0 = locked) and `town_workshop` rows (one per busy slot, quality rolled at craft start). Crafting uses only non-mutated crops of any freshness, lowest `pct` first (`svc.recipe_input_items`). Goods are items `goods:<recipe>:<quality>`. Only goods have a daily price: `svc.market_pct` hashes `guild:day:recipe` (no DB, so past days can be recomputed for the trend). `item_info` returns the market-free base price, which quest rewards use; `svc.goods_price` applies the market. The shop's `sell` skips goods; `TownDB.sell_goods` keeps the quantities that open quests need (`_quest_reserve`), reserving normal quality first.
  - DM notifications: `town_players.notify` (off/each/all, default off) is cycled by the home-page `notify` button. `TownCog.notify_loop` (every minute) calls `TownDB.pending_notifications`, which computes events with `svc.notify_events` and marks them in the same transaction via `notified` bits on `town_plots` (1 = ready, 2 = overripe warning; reset on planting) and `town_mining.notified`. A `discord.Forbidden` on DM sets notify off and `notify_failed=1`, which `/小鎮` shows once.
  - 活躍系統 / 期間活動 (v1.5) only run in the guilds listed in `config.json` `activity_guild_id` (one id or an array; empty = off; `cogs.town_cog.load_activity_guilds` → frozenset, `TownDB.activity_guilds` holds them as strings). Points, prizes and event facilities are per guild. `utils/activity_db.py` holds the tables and `ActivityDB` (shares `TownDB.tx`); `utils/event_service.py` holds pure schedule/facility rules; tunables in `data/town/activity.json` and `data/town/events.json`.
    - `activity.json` `open: false` = 準備中 mode (`svc.activity_open`): no points, no event start/settle, home 活動/活躍 buttons disabled, `/活躍` and activity/event pages show `closed_text`. Admin commands (`/活躍獎品`, `/活躍紀錄`) still work.
    - Activity points are added inside the existing town transaction via `TownDB._activity` → `activity_db.add_points` (kinds checkin/help/like/event, per-kind daily caps in `activity_daily`). `activity_points.month` not equal to this month counts as 0, so monthly reset and monthly prize restock (`monthly_qty − COUNT(redemptions this month)`) need no scheduler.
    - Redemption is two clicks (`actpick` → danger `actredeem`) and records `interaction.user.display_name`. Deleting a prize is a soft delete. `cogs/activity_cog.py` adds `/活躍`, `/活躍獎品 新增|刪除`, `/活躍紀錄` to that guild only (`tree.add_command(..., guild=)` + guild sync in `cog_load`), separate from the global sync in `main.py`. Custom prize emoji falls back to 🎁 at render time if the bot can't see it.
    - Events come from `events.json` `schedule` (TPE dates, 4-week periods). `TownCog.quest_loop` calls `ActivityDB.event_tick`, which records a start (announce) and settles ended events once (open facility pays out). 公共設施: `event_facilities` (one open per event), `event_donations`; each click donates `per_click` items and completion pays `round(Σvalue × reward_mult)` per donor and opens the next facility in the same transaction.
    - On the activity guild the home page has 5 rows (row 3 = event + 活躍, visitors on row 4).
- Announcements go through `utils/announce.send_announcement`, which sends to the channel set with `/設定公告` (`cogs/settings_cog.py`, stored in `guild_settings.announce_channel`) or falls back to the given channel.
- `ValorantCog` creates the `DatabaseManager` lazily (`__lazy_init_db`) on first command and caches MMR/match data in `valorant_accounts`.

## Gitignored runtime data

`config.json`, `*.db`, `data/*_users.json`, `data/reminder*`, `img/*`. Only `data/tarot_cards.json` under `data/` is tracked.
