# mirador-assetfeed

Hey, this is a small panel for [Mirador](https://github.com/jchultarsky/mirador). It looks at the tickers on your watchlist and shows which ones got a lot more mentions yesterday than on a normal day. We at AssetFeed made it, so it's a third-party thing, and the Mirador project has nothing to do with it. The numbers only change once a day. You need an AssetFeed API key, and there's a free one to start with. Your watchlist file is only read, never touched. I've only tried it on Linux so far, so if it breaks on your machine, tell me and I'll fix it.

## What a row shows

```
AAPL          450   4.5x ▁▁▁▁▁▁▁▁▁▁▁▁▁█  loud
BTC-USD       100   1.0x ▄▄▄▄▄▄▄▄▄▄▄▄▄▄
EURUSD=X  not covered
```

| Part | Meaning |
| --- | --- |
| `450` | mentions yesterday |
| `4.5x` | times the average of the days before |
| chart | the last two weeks |
| `loud` | at least `spike` times the usual and at least `min_mentions` mentions; goes to the top and adds a line to the Watch Log |
| Covered | `BTC-USD`, `ETH-USD`, `SOL-USD`, `DOGE-USD`, `ADA-USD`, `TRX-USD` and plain US stock tickers; anything else shows `not covered` |

## Install

```
# needs Mirador 1.6+ and Python 3.11+
pip install git+https://github.com/assetfeed/mirador-assetfeed
```

Add this to your Mirador config:

```toml
[[plugins]]
id = "assetfeed"
command = ["mirador-assetfeed"]

[layout]
rows = [
  { height = 100, panels = [{ widget = "assetfeed", width = 100 }] },
]
```

If that command isn't on your path, use `command = ["python", "-m", "mirador_assetfeed"]`.

## The key

Get one here: https://assetfeed.com/market-data/api

Press `k` in the panel and paste it, or set `ASSETFEED_API_KEY`. A pasted key is saved in the plugin's own folder (`mirador-assetfeed`, next to Mirador's data folder), readable by you only, and is only sent to the AssetFeed API.

## Settings

All optional, under `[plugins.config]`:

```toml
[plugins.config]
days = 14          # days of history to compare with (8 to 60)
spike = 2.0        # how many times the usual counts as loud
min_mentions = 20  # ignore tiny numbers
watchlist = "/path/to/watchlist.toml"   # only if yours is somewhere else

[plugins.config.symbols]
"SHIB-USD" = "crypto:shiba-inu"         # your own mapping for a symbol
```

## Keys in the panel

| Key | Action |
| --- | --- |
| `r` | refresh now |
| `k` | enter or change the API key |

## Tests

```
pip install pytest
pytest
```

## License

MIT, see LICENSE.
