# Deploy

The GitHub Pages site uses a separate Python API because Pages only serves static files.

1. In Render, create a new Blueprint from `prampido/publication-analytics-manessa` on the `main` branch.
2. Render reads `render.yaml` and asks for `CONSENSUS_API_KEY`. Enter the key in Render's prompt; do not add it to GitHub or the HTML.
3. Deploy the Blueprint. The frontend is configured for `https://publication-analytics-manessa-api-prampido.onrender.com`.
4. Check `https://publication-analytics-manessa-api-prampido.onrender.com/healthz`, then open `https://prampido.github.io/publication-analytics-manessa/` and confirm the key status and run a Consensus search.

If Render assigns a different service URL, update the `publication-api-base` meta value in `index.html` to match it. `ALLOWED_ORIGINS` in `render.yaml` must remain the GitHub Pages origin (`https://prampido.github.io`).

The Render service uses the Free plan, which can sleep when idle and take longer to answer the first request after inactivity.
