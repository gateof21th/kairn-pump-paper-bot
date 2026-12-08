# Pump.fun 6H Paper Bot — Flow Momentum + Qualifier

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/gateof21th/kairn-pump-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/gateof21th/kairn-pump-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

An entry for the [make.fun](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) bounty
"Pump.fun 6H Paper Bot Sprint" — a deterministic paper-trading bot for the
house `pumpfun-replay` harness (`agent-fun/replay/v2`), trading 10 SOL of
paper money on a frozen 6-hour pump.fun replay. Paper money only; no real
funds are traded.

## Strategy

Two engines share one order book:

* **Flow momentum (the earner).** Every streamed TradeEvent is taped per mint.
  A curve is bought only when its trailing 150-slot tape shows broad,
  accelerating demand: net inflow ≥ 1.2 SOL from ≥ 6 buy trades and ≥ 4
  distinct wallets, no single wallet above 65% of the buy flow, the newer half
  of the window pulling ≥ 1.3× the older half's net flow, and the price up
  1.04×–2.60× over the window — on a curve aged past its bundled-launch phase
  with 2.5–90 SOL of real reserves. Positions exit whole on a hard stop
  (−20%), an armed trailing stop, a flow fade, or a maximum hold.
* **Qualifier (the guardrail keeper).** The bounty only ranks entries that
  round-trip at least 0.01 SOL on each of at least 20 coins with drawdown
  ≤ 50%. Whenever progress toward 20 round-tripped coins stalls for 600
  slots, the bot round-trips a small 0.015 SOL probe on the deepest available
  curve, selling it back after a short hold.

Everything is deterministic: integer math only, no clock, no randomness, and
candidate lists are sorted by an explicit key before any order is placed, so
the harness's two executions produce byte-identical action logs.

## Layout

* `main.py` — the strategy (entrypoint; the grader runs `python3 -P -s /bot/main.py`).
* `vendor/makefun_bot.py` — the kit's Python SDK shim for the replay protocol.

## License

MIT — see `LICENSE`.
