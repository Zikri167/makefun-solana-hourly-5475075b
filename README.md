# Hourly Solana Trading Bot Sprint — entry

[![make.fun competition](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/competitions/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Zikri167/makefun-solana-hourly-5475075b/rank.svg)](https://make.fun/competitions/u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Zikri167/makefun-solana-hourly-5475075b/reward.svg)](https://make.fun/competitions/u-vinzsenzo-hourly-solana-trading-5475075b)

Competition: https://make.fun/competitions/u-vinzsenzo-hourly-solana-trading-5475075b

A deterministic Python 3.13 (standard library only) bot for the hourly
Solana paper-trading replay across FARTCOIN, JITOSOL, POPCAT, RAY, SOL,
WETH and WIF.

## Strategy

Cash is the default position — the bot is never forced to be invested,
which is how it beats buy-and-hold when the tape falls. Two sleeves spend
that cash only when conditions justify it:

- **Dip sleeve.** An asset down at least 5% over 24 hours whose latest
  hour has stabilised (no worse than about -0.5%) is bought at roughly
  24% of equity, at most three per bar. Exits: a trailing exit once the
  peak profit over all-in cost reaches +4.5% (out on a 2% pullback from
  that peak, or outright at +8%), a stop-loss at -5%, or a 24-bar time
  stop. Cooldowns after an exit are 2 bars after a profitable exit, 10
  after a stop-loss, and 6 otherwise.
- **Trend sleeve.** Only when at least 6 of the 7 assets are green over
  24 hours does the bot buy the strongest names (24h return at least
  +2%, at most four assets) at roughly 20% of equity each. Exits: a
  trailing stop 4% below the peak since entry, a -5% stop-loss, or the
  24h return rolling below -1%.

Total exposure is capped near 96% of equity and every order respects the
25% per-asset weight cap, available cash, and pool depth: order size is
shrunk when the modelled price impact would exceed about 60 bps, and
`max_slippage_bps` is set from the expected impact plus a gap allowance
(wider for exits than entries, so stop-losses are not refused).

A late-window insurance routine places small rotating probes in the most
liquid assets if the trade count is still short of the 8-trade minimum,
so a quiet tape cannot disqualify the entry. No randomness, no wall
clock, fixed asset ordering: two runs produce identical orders.

## Layout

- `main.py` — the strategy.
- `vendor/makefun_bars.py` — the competition SDK shim, copied unchanged.

## License

MIT, see `LICENSE`.
