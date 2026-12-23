# Strength tuning

Elo and schedule spots are tuned on early seasons only, then checked on later ones.

## NFL

Best on 2006-2017: K 20, home edge 48, season carry-over 0.5, rest 10 points a day.

| Seasons | Games | Elo log loss | Elo accuracy | Elo without rest | Market accuracy | Market log loss |
|---|---|---|---|---|---|---|
| 2006-2017 | 3198 | 0.6248 | 65.2% | 65.0% | 66.4% | 0.6098 |
| 2018-2023 | 1650 | 0.6410 | 62.7% | 62.5% | 65.4% | 0.6127 |
| 2024-2026 | 791 | 0.6205 | 65.6% | 65.7% | 67.9% | 0.6023 |

Market + Elo, fitted on 2018-2023: market weight 1.18, Elo weight -0.21 (Elo's share -22%).

On 2024-2026:

| Elo share | Accuracy | Log loss |
|---|---|---|
| 0% | 67.9% | 0.6023 |
| 10% | 68.3% | 0.6023 |
| 25% | 68.4% | 0.6030 |
| 50% | 67.8% | 0.6062 |
| 100% | 65.6% | 0.6205 |

## NBA

Best on the 2024 and 2025 seasons: K 10, home edge 35, season carry-over 0.4, rest 10 points a day, back-to-back 60 points.

| Season | Games | Elo log loss | Elo accuracy | Elo without schedule spots |
|---|---|---|---|---|
| 2024 | 1166 | 0.6105 | 66.0% | 64.1% |
| 2025 | 1159 | 0.6042 | 66.1% | 65.5% |
| 2026 | 1160 | 0.5988 | 68.4% | 69.2% |

Games where only one team was on a back-to-back (2024-2025): 616; the tired team lost 58.0%.

## Settings to use

```
"nfl": EloSettings(k=20, home=48, carry=0.5, rest_pts=10, b2b_pts=0.0),
"nba": EloSettings(k=10, home=35, carry=0.4, rest_pts=10, b2b_pts=60),
```
