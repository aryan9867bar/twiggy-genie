| Metric | Result |
|---|---|
| Date | 2026-12-26 |
| Model | openai/gpt-oss-120b |
| Turns by planner | llm 29, code 21, rules 5 |
| Task success | 22/25 |
| Needed one follow-up (dish unsafe or not sold in that city) | 9 |
| No valid answer exists in the dataset (agent must decline) | 0 |
| Diet or allergen violations | 0 |
| Average tool calls per intent | 5.1 |
| Latency per turn, median / p95 | 616 / 2104 ms |
| Tokens in / out | 147054 / 18636 |
| LLM cost, total | $0.0332 |

- FAILED 5 “order 10 paneer biryanis for the office” (Pune): no cart, and no alternative offered

- FAILED 15 “chicken biryani for two” (Delhi): no cart, and no alternative offered

- FAILED 24 “chinese food, I am allergic to soy” (Chennai): no dish in the cart; 0 orders after the final yes
