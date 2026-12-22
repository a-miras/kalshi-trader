# Weather model v1: results

Measured on December 22, 2026 with `make model-data` and `make model-report`. Lower scores are better everywhere.

**Kalshi's prices are clearly more accurate than this model.** Mixing the model in, at half or at a quarter, also made the price worse at every time tested. Over 2026 the correction improves on plain NBM by about 2%. It isn't better everywhere: on the days with prices, plain NBM did better at 5 AM on the day itself, and in Los Angeles.

How it was tested:

- For each month the model was fitted only on the year before it, then scored on that month.
- The learning window and how strongly to trust few days were chosen on 2024 and 2025. Nothing was chosen on the days below.
- Against prices, the model saw only forecasts already published at that moment. The price is the middle of bid and ask, scaled so a day's brackets add up to 1.

## Forecasts, 2026-01-01 to 2026-12-21

Ranked probability score over whole degrees, against NBM taken at face value.

|  | Forecasts | Model | Plain NBM | Difference |
| --- | --- | --- | --- | --- |
| All | 14890 | 1.452 | 1.486 | -2.3% |
| 17 hours ahead | 2484 | 1.359 | 1.367 | -0.6% |
| 23 hours ahead | 2477 | 1.382 | 1.423 | -2.9% |
| 29 hours ahead | 2484 | 1.430 | 1.469 | -2.6% |
| 35 hours ahead | 2484 | 1.482 | 1.526 | -2.8% |
| 41 hours ahead | 2484 | 1.512 | 1.536 | -1.5% |
| 47 hours ahead | 2477 | 1.545 | 1.595 | -3.1% |
| New York | 2128 | 1.570 | 1.681 | -6.6% |
| Chicago | 2128 | 1.563 | 1.617 | -3.4% |
| Miami | 2122 | 0.886 | 0.890 | -0.5% |
| Austin | 2128 | 1.382 | 1.387 | -0.4% |
| Los Angeles | 2128 | 1.578 | 1.652 | -4.4% |
| Denver | 2128 | 1.538 | 1.508 | +2.0% |
| Philadelphia | 2128 | 1.642 | 1.663 | -1.3% |

## Against Kalshi's prices

Brier score per bracket, October 22 to December 21, 2026. City rows combine all four times.

|  | City-days | Kalshi's price | Model | Plain NBM | Half model, half price | Quarter model |
| --- | --- | --- | --- | --- | --- | --- |
| day before, 11 AM Eastern | 421 | 0.0972 | 0.1207 | 0.1241 | 0.1041 | 0.0995 |
| day before, 4 PM Eastern | 415 | 0.0952 | 0.1187 | 0.1215 | 0.1011 | 0.0967 |
| evening before, 10 PM Eastern | 421 | 0.0922 | 0.1183 | 0.1214 | 0.0993 | 0.0943 |
| same day, 5 AM Eastern | 418 | 0.0875 | 0.1232 | 0.1190 | 0.0973 | 0.0904 |
| New York | 239 | 0.0826 | 0.1152 | 0.1235 | 0.0925 | 0.0860 |
| Chicago | 240 | 0.0930 | 0.1253 | 0.1309 | 0.1005 | 0.0946 |
| Miami | 237 | 0.0940 | 0.1098 | 0.1102 | 0.0986 | 0.0955 |
| Austin | 239 | 0.0996 | 0.1274 | 0.1279 | 0.1068 | 0.1015 |
| Los Angeles | 244 | 0.0912 | 0.1136 | 0.1052 | 0.0971 | 0.0928 |
| Denver | 239 | 0.1077 | 0.1303 | 0.1333 | 0.1132 | 0.1090 |
| Philadelphia | 237 | 0.0833 | 0.1199 | 0.1198 | 0.0943 | 0.0870 |

95% ranges (above zero: the price was better):

| Worse than the price by | Model | Plain NBM | Half model, half price | Quarter model |
| --- | --- | --- | --- | --- |
| day before, 11 AM Eastern | +0.0187 to +0.0281 | +0.0208 to +0.0326 | +0.0046 to +0.0091 | +0.0011 to +0.0033 |
| day before, 4 PM Eastern | +0.0180 to +0.0287 | +0.0196 to +0.0329 | +0.0031 to +0.0084 | +0.0001 to +0.0027 |
| evening before, 10 PM Eastern | +0.0206 to +0.0316 | +0.0227 to +0.0356 | +0.0045 to +0.0097 | +0.0008 to +0.0033 |
| same day, 5 AM Eastern | +0.0295 to +0.0419 | +0.0254 to +0.0376 | +0.0071 to +0.0123 | +0.0015 to +0.0041 |

## What this doesn't show

- Trades, fees, and whether waiting orders would fill.
- Other seasons against prices. Kalshi's prices were downloaded for two months of autumn and early winter only.
- Afternoon trading on the day itself, when the model is silent.
