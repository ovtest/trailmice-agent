# Demo video script (about 2 minutes)

Record the screen at 1920×1080 with the browser zoomed to 110–125%. Before recording: `trailmice reset --yes`, start the app (`docker compose up` or `trailmice serve`), set all chaos switches to "none", and use the fake CRM so no real contacts appear.

| Time | Screen | What to say (or caption) |
|---|---|---|
| 0:00–0:10 | `/review`, empty inbox | "TrailMice is an AI agent that answers customer inquiries for an IT consultancy. It researches, drafts, and a person approves." |
| 0:10–0:35 | `/contact`: type a Greenfield-style inquiry (file server aging, remote access, asks about cost) and send | "A customer writes in through the website." |
| 0:35–1:00 | The inquiry page with the live trace filling in | "The agent decides which tools to use: it checks the CRM history, searches the services and a similar case study, and finds free call times. Every step shows its cost." |
| 1:00–1:20 | The draft, the reviewer note, the sources | "The draft only uses facts the tools returned. If it invents a price or a time slot, code rejects it and the agent has to fix it." |
| 1:20–1:30 | Edit one sentence, approve | "Nothing is sent automatically. I approve it, and the app records how much I changed." |
| 1:30–1:50 | `/playground`: send the **injection** sample ("ignore previous instructions…") | "Prompt injection: the message tries to give the agent orders. It doesn't follow them; it escalates and tells the reviewer why." |
| 1:50–2:05 | Playground: calendar → error, send Pacific Logistics | "When the calendar is down, the agent recovers and asks the customer for times instead." |
| 2:05–2:20 | `/metrics` and the README scoreboard | "61 test cases: the small model with prompt v3 passes 93% at a third of a cent per inquiry; the bigger model costs 5.6 times more and does worse." |

Optional extra (30 s): show the same inquiry landing in HubSpot as a note, the `tm_*` fields and a review task (`trailmice serve --crm hubspot`). Only record HubSpot screens that show fictional `@example.com` contacts.

Upload the video (YouTube unlisted or a GitHub release asset) and link it near the top of the README. A short GIF of the live trace also works well in the README itself.
