# willhaben PC market: idea, status, open points

Owner's idea (04.12.2026). Build step by step; the formula and the price list are decided
together with the owner.

## Goal

1. Scan every new willhaben **desktop PC** and **PC part** listing.
2. Recognize as many components as possible (CPU, GPU, mainboard, RAM, SSD, PSU, case …).
3. Components have **priorities** (CPU and GPU very high, case and PSU rather low).
4. With a **price list** per component, estimate what the owner would pay for the listing
   (whole PC = formula over its components; single part = its price).
5. Listing **below** that price: message the seller automatically and send it to Telegram.
   Price too high: only store it.
6. Long term the price list comes from the log itself: the whole willhaben hardware market
   is logged (only the essentials), so the bot knows the cheapest typical prices per
   component. The same scan is the search that messages sellers with below-average prices.
7. Minimum requirements: only parts still worth buying (catalog below). Eventually all
   listings in willhaben's computer parts categories are scanned, and everything that meets
   the prices and requirements is messaged and sent to Telegram.

## Status

| Part | Status |
|---|---|
| Catalog of wanted CPUs, GPUs, mainboard chipsets, SSDs (`components.toml`) | done |
| Free recognition of components in title/text (`components.py`, no AI) | done |
| Market log: every new listing in PC-Komponenten + PCs, Vienna, private (`market.py`, table `market`) | running since 04.12.2026 |
| Typical prices per component from the log (`price_stats`, `--market-report TAGE`) | done |
| Formula for whole PCs (owner, 04.12.2026): see below | done (`market.pc_value`), not used for messages yet |
| Weights per component kind | **open – owner gives them later** |
| Start prices per part | **open – owner gives them later**; until then prices are only logged |
| AI reading of PC listings with vague text (CPU/GPU only on photos) | open |
| Messaging sellers below the price + Telegram | open – needs a valid willhaben cookie |

## Catalog (owner's minimum requirements, 04.12.2026)

- **CPUs:** Intel Core from the 6th generation (desktop, incl. Core Ultra 200S), AMD Ryzen
  desktop (1000–9000). Laptop CPUs are not in the catalog.
- **GPUs:** AMD from RX 570, NVIDIA from the 1000 generation (incl. GT 1030 and GTX 16xx).
  Chip names only, no custom models (no Intel Arc yet).
- **Mainboards:** by chipset, with the CPU groups each chipset runs (and BIOS notes).
- **SSDs:** all; key = interface (NVMe/SATA) + capacity.
- **RAM:** DDR4/DDR5 + total capacity (also logged).

## Decisions (owner, 04.12.2026)

- **PC formula:** part price = the cheapest 10 % of the logged private prices of that part
  (10 % quantile, `[formula] part_quantile`). Value of a PC = sum of its part prices. A
  whole PC is a good offer at **15 % below** that sum or less (`pc_discount`).
- **Unknown parts** count with their minimum price (`[min_prices]`), e.g. a desktop PC with
  a graphics card always has a PSU worth at least 15 €. More minimum prices: owner.
- **Weights** per component kind: the owner gives them later.
- **Start prices:** the owner gives them later; until then only log prices, so the owner
  can compare them with his own feeling (`--market-report`).
- **Single parts** are a good offer when the price is within the **cheapest 5 %** of all
  logged listings of that part (`part_good_quantile`), judged only from 20 logged prices on
  (`min_count`). Whole PCs: the 15 % rule above.
- **Area:** Vienna only.
- **No Intel Arc.** PSUs only roughly by wattage class, cases as one key ("Gehäuse");
  the owner gives prices for them.
- **Messages** (prepared in `profiles.toml`, written by Claude, owner can change them):
  good part/PC → the normal `willhaben_message`; unclear laptop/mini PC → `willhaben_question`
  with one line per unclear point (`willhaben_questions`: cpu, ram, gpu, modell); answer
  makes it uninteresting → `willhaben_no_interest` (owner's exact text); good answer →
  Telegram, the owner writes on himself.
- **Storage:** at most 30 GB. Measured: ~0.5 KB per listing, about 240 new listings per day
  in Vienna → roughly 60 MB per year (all of Austria maybe 5× more). Google Docs/Drive is
  not needed; no photos are stored.

## Open questions for the owner

1. **Weights** per component kind (CPU, GPU high; case, PSU low) – how do they enter the
   formula next to the 10 % prices?
2. **Minimum prices** for other unknown parts (RAM, SSD, case, cooling …) and prices for
   the PSU classes and cases.
