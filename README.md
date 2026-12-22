# MTG Assistant

A local-first web app to help build Magic: the Gathering decks from your own
collection. Import your cards, describe in plain French the deck you want, and
get Commander suggestions you can actually build — with a completeness analysis
and a budget-constrained buylist priced in EUR.

> This release: ManaBox import, French natural-language intent via **Claude
> (Anthropic API)**, Commander suggestions with gap analysis and an EUR buylist
> across **Commander, Duel Commander and Pauper Commander**, full Commander
> decklist generation, **60-card format archetype research**
> (Standard, Pauper, Modern, Pioneer, Legacy, Vintage, Premodern) grounded by Brave Search + validated
> against Scryfall, and an **iterative chat** that drives the whole pipeline by
> conversation (tool-calling).

## How it works

0. **Pick a profile** — several people can share the app, each with their own
   collection. Switch profiles from the top bar (create/delete too). No accounts
   or passwords; the active profile is remembered in a cookie.
1. **Import your collection** — upload a **ManaBox CSV** export. Cards are stored
   per profile in a local SQLite database (quantity, set, foil, condition,
   Scryfall id).
2. **Describe your wish** — e.g. *« un deck Commander aristocrats sacrifice en
   noir/rouge, budget 50€ »*. **Claude** (Anthropic API) turns it into a
   structured intent (format, colours, theme, budget). If no API key is set, a
   heuristic parser takes over so the app keeps working.
3. **Get suggestions** — for the legal commanders you own that match the
   requested colours, the app looks up [EDHREC](https://edhrec.com) and reports
   how many of each commander's most-played cards you already have. It **also
   proposes commanders you don't own** but that your cards point to: for a
   sample of your cards it asks EDHREC which commanders most play them, ranks the
   candidates by how many of your cards link to each, then keeps the ones that
   fit the requested colours, theme and budget (the commander's own EUR price is
   counted against the budget). Proposed commanders are tagged *non possédé* with
   their price, total acquisition cost, and the owned cards that led to them.
   Three Commander variants are supported: **Commander** (default), **Duel
   Commander** (1v1, ask for *« un deck duel commander »*) and **Pauper
   Commander** (mostly-common decks, aka PDH, ask for *« un deck pauper
   commander »* or *« PDH »*). EDHREC has no dedicated section for the latter
   two, so they reuse the regular Commander page's popularity/recommended-card
   data, filtered through **Scryfall's legality** for the variant (Duel
   Commander's banned list, Pauper Commander's commons-only restriction) —
   applied to both the commander itself and every recommended card.

   **Search beyond your collection** — tick *« Chercher des commandants
   au-delà de ma collection »* on the home form, or ask the chat to search
   without limiting to your cards (*« cherche sur EDHREC des commandants
   dragons, indépendamment de ma collection »*), and the app finds candidate
   commanders for the requested theme **independently of what you own**: from
   EDHREC's **theme/typal pages** (the commanders most played for that theme)
   and from the **local Scryfall pool** (commander-eligible legendaries whose
   text or type matches the theme). It works even with an empty collection.
   Each candidate is still compared to your collection for information
   (completion %, budget-constrained buylist, owned or not). In the chat you
   then **validate** the commander(s) you keep — tick *Retenir* on the cards
   and hit *Valider la sélection*, or just say *« je retiens X et Y »* — and
   the conversation resumes normally: the generated decklists reuse and flag
   the cards from your collection that fit the retained commanders.
4. **Buylist** — the missing cards are priced in EUR from
   [Scryfall](https://scryfall.com)'s Cardmarket data, and the most synergistic
   ones are picked greedily within your budget. A **total budget** and a
   **per-card price cap** are independent constraints — e.g. "budget 30€ mais
   pas plus de 5€ par carte" never adds a single card over 5€, even with
   budget left. Works everywhere a budget does: Commander suggestions, the
   generated decklist, 60-card archetypes, and pool-build bonus cards.
5. **Generate a full decklist** — from any suggested commander, build a complete
   100-card Commander deck: owned cards are reused, missing ones bought within
   budget (ranked by popularity-per-euro so the deck stays complete), lands
   topped up with basics. Each card is tagged *owned* / *to buy*, with a
   copy-paste export and an optional LLM-written game-plan summary.
6. **60-card formats** — describe a wish for Standard, Pauper, Modern, Legacy,
   Vintage, **Premodern**… and the
   app researches the **archetype**: Brave Search surfaces recent meta pages, the
   LLM proposes the archetype's key cards, **every card is validated against
   Scryfall** (it must exist and be legal in the format, else it's dropped), then
   gap analysis vs your collection + an EUR buylist. This is an archetype base —
   not an exact tournament list — because the popular decklist sites are
   Cloudflare-blocked.
7. **Build from a list** (`/build`) — give the app a **card list you provide**
   (paste, `.txt`, or ManaBox-style `.csv`), independent of your collection, pick
   a **format**, and it tells you which cards to keep for a legal deck:
   - **Limited** (draft/sealed): the strongest 40-card deck, basics added.
   - **Commander / Duel Commander / Pauper Commander**: a 100-card singleton
     deck with a commander chosen from the list, the other 99 kept within its
     colour identity and within the variant's own Scryfall legality.
   - **Modern / Pauper / Standard / Pioneer / Legacy / Vintage / Premodern**:
     a 60-card deck with **format legality enforced** (illegal cards dropped).

   Every card is resolved against Scryfall; **Claude picks the deck**
   (auto-choosing the best colours, or honouring colours/theme you specify),
   grounded so the deck is always a subset of your list. For the
   constructed/Commander formats it **also recommends bonus cards beyond the
   deck count** — synergistic cards **you already own** (from your imported
   collection) plus a few **to buy** (priced in EUR within an optional budget).
   The result opens **in the chat**, so you can refine it in conversation
   (*« plutôt en bleu »*, *« plus agressif »*, *« passe-le en Pauper »*). Without
   an API key a heuristic builder takes over. The engine is format-generic
   (a `FormatSpec` registry in `poolbuild.py`): adding a format is a spec entry.
8. **Iterative chat** (`/chat`) — instead of one-shot forms, hold a conversation.
   **Claude** drives the whole pipeline through **tool-calling**: it inspects your
   collection, suggests commanders, researches 60-card archetypes, generates full
   decklists and looks up cards — all on demand, replying in French and keeping
   context, so you can refine (*« plutôt en mono-noir »*, *« monte le budget à
   80 € »*) without re-typing everything. The chat is **interactive**: when your
   request is vague it asks a clarifying question (format? couleurs? budget?)
   before building anything. Once a deck or set of suggestions exists, the latest
   one is **replayed into the model's context**, so follow-up questions (*«
   pourquoi cette carte ? »*, *« quelle est la courbe de mana ? »*, *« quelles
   cartes acheter en priorité ? »*) are answered from the deck already built —
   **without regenerating it** (no repeated EDHREC/Scryfall calls). Conversations
   are saved per profile. The model never names a card outside a tool result (or
   the replayed context of a previous tool result), so suggestions stay grounded.
   Without an API key the chat falls back to a one-shot analysis.
9. **Local synergy search** (`app/cardsearch.py`) — one of the chat's tools,
   `search_cards`, scans the whole local card database (colours, type line,
   ability keywords, oracle text, mana value, legality), so Claude can find
   real cards matching a strategy ("sacrifice de créatures en mono-noir",
   "affinité artefacts", "tribal zombie") beyond EDHREC's popularity data or
   its own training knowledge. Every result is an actual card, safe to name
   directly in the reply.

10. **Rules judge** (`/rules`) — ask any rules question in French, general
   ("comment fonctionne le piétinement contre un bloqueur deathtouch ?") or
   about a precise board state naming the cards involved. The judge answers
   **directly first, then explains step by step**, citing the official
   [Comprehensive Rules](https://magic.wizards.com/en/rules): every `[702.19b]`
   is a link opening the full rule (with its parent rule, chapter, subrules and
   official examples) in a side drawer. Citations are **verified** against the
   stored rules — a number the model made up is flagged, never linked. Card
   questions go through Scryfall for the exact Oracle text and Gatherer
   rulings. The rules document is downloaded from wizards.com (the `.txt`
   edition), re-checked **monthly** in the background (`MTG_RULES_REFRESH_DAYS`)
   and re-imported when a new version is published; the tab shows the
   effective date and has a manual refresh button (`python -m app.rules` from
   the CLI, or `python -m app.rules <file.txt>` to import a downloaded copy).

Card data comes from Scryfall's [bulk-data exports](https://scryfall.com/docs/api/bulk-data)
(`app/bulk_data.py`), refreshed automatically in the background every 24h —
see below. EDHREC pages are still resolved **on demand and cached** in SQLite.

### Bracket analysis

The **Bracket** tab rates a multiplayer Commander deck against the official
bracket system as updated on December 14, 2026. It accepts a pasted list, a
`.txt` file, or one click on any deck found in your ManaBox import (the
commander is asked once per deck, since the export does not name it), and generated decks have an *Analyser
le bracket* button. The page shows a table of criteria against brackets (Game
Changers, permanent fast mana, two-card combos, extra turns, mass land denial,
pace) with the cards behind each result. Combos come from
[Commander Spellbook](https://commanderspellbook.com), which receives the
decklist. The earliest eliminations and wins come from a simplified simulation
without opposition: it can raise the bracket when the deck is clearly fast, but a
slow result proves nothing. With an API key, Claude can add an advisory opinion.

The chat can run the same analysis on the last generated deck, one of your
ManaBox decks or a list pasted in the conversation, and test cuts or additions
(*« et sans Blood Moon ? »*).

## Requirements

- Python 3.11+
- An **Anthropic API key** for the LLM (intent parsing, 60-card archetypes, deck
  game-plans). Uses **`claude-opus-5-5`** by default — strong card-pool
  knowledge and French. Thinking depth is set per task (`MTG_EFFORT_*`). Put it in `.env`:

  ```bash
  echo 'ANTHROPIC_API_KEY=sk-ant-...' >> .env
  ```

  Without a key the app still runs: intent parsing falls back to a heuristic and
  60-card research / game-plans are skipped. Commander suggestions, gap analysis,
  buylist and full decklist generation all work key-free (EDHREC + Scryfall).

## Run locally

```bash
./run.sh
```

Then open <http://127.0.0.1:8000>.

### Secrets (`.env`)

Keys live in a local **`.env`** file (gitignored — never committed); both
`run.sh` and the launchd service load it automatically:

```bash
ANTHROPIC_API_KEY=sk-ant-...      # LLM (intent, 60-card archetypes, game plans)
MTG_BRAVE_API_KEY=your-brave-key  # 60-card web research (free tier ≈ 2000 req/mo)
```

Without the Brave key, 60-card research still runs but ungrounded (Claude
proposes from its own knowledge only, still Scryfall-validated).

### Card data (Scryfall bulk exports)

`app/scryfall.py` resolves cards from the local cache first and only calls the
live API on a cache miss. That cache is filled from two of Scryfall's
[bulk-data exports](https://scryfall.com/docs/api/bulk-data), imported by
`app/bulk_data.py`:

- **`oracle_cards`** (~180 MB) — one row per Oracle ID, Scryfall's own pick of
  the canonical printing. Fills the by-name cache, reproducing what a live
  `/cards/collection` name lookup used to return.
- **`all_cards`** (~2.5 GB, every printing in every language) — fills the
  by-id cache (`id:<uuid>`), so an exact printing resolves without a live
  call, including foreign-language prints a ManaBox export might reference.
  `default_cards` (English-only, ~550 MB) would cover the common case for
  less bandwidth, but `all_cards` was kept so foreign-language printings
  resolve too.

Card **artwork** doesn't need a separate fetch: every card object in both
exports already carries `image_uris` for its own printing, which is all
`scryfall.image()` reads. A dedicated `unique_artwork` bulk file (or per-card
image API calls) would only add value for a gallery of alternate arts per
card, which this app doesn't have — so it's skipped.

The app checks hourly and re-imports whichever export is more than
`MTG_BULK_REFRESH_HOURS` old (default 24h), running in a background thread so
a slow import never blocks startup or requests — see
`bulk_data.start_background_refresh()` in `app/main.py`.

To bootstrap from a file already downloaded by hand (as documented on the
bulk-data page) instead of waiting for the first automatic import:

```bash
python -m app.bulk_data all-cards-20260701092749.jsonl
```

This imports the local file (no network call for the big export) and then
fetches the much smaller `oracle_cards` export to fill the by-name cache.
Without a path argument, `python -m app.bulk_data` downloads both exports
fresh from the API.

### Configuration (environment variables)

| Variable             | Default                     | Meaning                              |
| -------------------- | --------------------------- | ------------------------------------ |
| `MTG_DB_PATH`        | `data/app.db`               | SQLite database location             |
| `MTG_MIN_DECKS`      | `1`                         | Min EDHREC decks for a commander     |
| `MTG_DISCOVERY`      | `1`                         | Propose commanders you don't own (`0` to disable) |
| `MTG_DISCOVERY_CARD_LIMIT` | `40`                  | Owned cards probed for discovery     |
| `MTG_DISCOVERY_POOL` | `20`                        | Candidate commanders resolved + filtered |
| `MTG_DISCOVERY_LIMIT`| `4`                         | Proposed (unowned) commanders shown  |
| `MTG_FINDER_THEME_LIMIT` | `4`                     | EDHREC theme pages probed per search |
| `MTG_FINDER_POOL`    | `30`                        | Finder candidates resolved + filtered |
| `MTG_FINDER_LIMIT`   | `8`                         | Finder commanders scored + shown     |
| `ANTHROPIC_API_KEY`  | *(empty)*                   | Anthropic API key (read by the SDK)  |
| `MTG_ANTHROPIC_MODEL`| `claude-opus-5-5`           | Claude model used for all LLM tasks  |
| `MTG_ANTHROPIC_GAMEPLAN_MAX_TOKENS` | `4000`       | Commander game-plan budget (thinking included) |
| `MTG_EFFORT_INTENT` / `_QUERY` / `_PROFILE` / `_GAMEPLAN` | `low` | Effort for wish parsing, FR→Scryfall query, play-style memory, game plan |
| `MTG_EFFORT_DECK` / `_CHAT` / `_JUDGE` | `high`    | Effort for deck proposals (list, Limited, 60 cards), chat agent, rules judge |
| `MTG_EFFORT_BRACKET` | `medium` | Effort for the advisory bracket opinion |
| `MTG_BRACKET_GAMES` | `600` | Simulated games per bracket analysis |
| `MTG_CHAT_MAX_TOOL_ITERS` | `6`                    | Max tool-call rounds per chat turn   |
| `MTG_CHAT_HISTORY`   | `16`                        | Past messages replayed to the API    |
| `MTG_LIMITED_DECK_SIZE` | `40`                     | Limited deck size (build-from-a-list) |
| `MTG_LIMITED_LANDS`  | `17`                        | Limited land target (basics added)   |
| `MTG_BONUS_OWNED_SCAN` | `200`                     | Owned cards scanned for bonus synergy |
| `MTG_BONUS_OWNED_MAX` | `12`                       | Owned bonus cards shown              |
| `MTG_BONUS_BUY_MAX`  | `10`                        | To-buy bonus cards suggested         |
| `MTG_CACHE_TTL_DAYS` | `7`                         | Card / EDHREC cache freshness        |
| `MTG_PRICE_TTL_DAYS` | `1`                         | Price cache freshness                |
| `MTG_CURRENCY`       | `EUR`                       | Budget currency (Cardmarket)         |
| `MTG_BRAVE_API_KEY`  | *(empty)*                   | Brave Search key (Phase 2 research)  |
| `MTG_BULK_AUTO_REFRESH` | `1`                      | Auto-refresh Scryfall bulk data (`0` to disable) |
| `MTG_BULK_REFRESH_HOURS` | `24`                    | Max age before a bulk export is re-imported |

### Tests

```bash
source .venv/bin/activate
pytest
```

## Deploy as a background service + Cloudflare tunnel

Same model as the sibling `commander-analysis` app: a launchd LaunchAgent binds
the app to `127.0.0.1`, and a single Cloudflare tunnel routes a subdomain to it,
protected by Cloudflare Access (limited to your email).

```bash
./deploy/install-service.sh            # label com.phase.mtg, port 8771
```

Then add the subdomain to your existing tunnel's `config.yml` ingress (see
`deploy/tunnel-ingress.snippet.yml`), point DNS at the tunnel, and add a
Cloudflare Access policy. Remove later with `./deploy/uninstall-service.sh`.

## Notes & limitations

- **Commander** is the strongest path (EDHREC-backed, fully data-driven).
- **60-card formats** are archetype suggestions, not exact tournament lists: the
  popular decklist sites (MTGGoldfish, mtgdecks) are Cloudflare-blocked, so the
  app researches the archetype with Brave + Claude and validates every card via
  Scryfall.
- **EDHREC has no official API**; this uses its public JSON endpoints. If the
  payload shape changes, `app/edhrec.py` is the single place to adjust.
- For Commander, the LLM never names cards — it only structures your request and
  summarises a chosen list — so suggestions can't be hallucinated. For 60-card,
  the LLM does name cards, but Scryfall validation filters out anything that
  isn't a real, format-legal card.
- First analysis of a large collection makes many Scryfall/EDHREC calls;
  caching makes later runs fast.

## Project layout

```
app/
  config.py     settings (env-overridable)
  db.py         SQLite: profiles + per-profile collection + Scryfall/EDHREC caches
  manabox.py    ManaBox CSV → collection rows
  parsing.py    plain-text decklist parser (reused)
  scryfall.py   card resolution, prices (EUR), images, legality
  bulk_data.py  Scryfall bulk-data import (cache fill) + 24h auto-refresh
  cardsearch.py local full-database search: type/keywords/oracle text/legality
  textutil.py   render LLM free text as clean paragraphs (strips stray Markdown)
  edhrec.py     commander pages: popularity + recommended cards
  commanders.py legal-commander detection
  llm.py        Anthropic (Claude) client: JSON intent, archetypes, game plans
  intent.py     French wish → structured intent (LLM + heuristic fallback)
  analysis.py   intent-aware commander ranking + gap analysis + theme finder
  buylist.py    budget-constrained EUR shopping list
  deckgen.py    full 100-card Commander decklist builder
  research.py   Brave Search client (web research)
  formats60.py  60-card archetype pipeline (research + Scryfall validation)
  poolbuild.py  build-from-a-list engine (Limited/Commander/60-card) + bonus
  chat.py       iterative chat: agent loop + tools over the pipeline
  rules.py      Comprehensive Rules: download/parse/store/search + monthly check
  judge.py      "Règles" tab: rules judge (CR citations verified, card rulings)
  main.py       FastAPI routes + templates
deploy/         launchd service + Cloudflare tunnel snippet
tests/          pytest
```
