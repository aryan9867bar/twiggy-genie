| Metric | Result |
|---|---|
| Date | 2026-12-26 |
| Model | none (built-in rule planner) |
| Turns by planner | rules 56, code 34 |
| Task success | 37/40 |
| Needed one follow-up (dish unsafe or not sold in that city) | 16 |
| Diet or allergen violations | 0 |
| Average tool calls per intent | 5.0 |
| Latency per turn, median / p95 | 36 / 69 ms |
| Tokens in / out | 0 / 0 |
| LLM cost, total | $0 |

- FAILED 10 “chinese food, I am allergic to soy” (Hyderabad): no dish in the cart; 0 orders after the final yes

- FAILED 20 “a dessert under 150” (Mumbai): no dish in the cart; 0 orders after the final yes

- FAILED 34 “a dessert under 150” (Hyderabad): no dish in the cart; 0 orders after the final yes
