(function (global) {
  function computeSignalMetrics(rows) {
    const listAll = Array.isArray(rows) ? rows : [];
    const closed = listAll
      .filter((r) => r && r.status === "CLOSED" && typeof r.realized_r === "number")
      .sort((a, b) => new Date(a.closed_at || 0) - new Date(b.closed_at || 0));

    function summarize(list) {
      const n = list.length;
      if (n === 0) {
        return {
          count: 0,
          winRatePct: null,
          avgR: null,
          expectancyR: null,
          netR: 0,
          maxDrawdownR: 0,
        };
      }

      const wins = list.filter((r) => r.realized_r > 0);
      const losses = list.filter((r) => r.realized_r < 0);

      const winRate = wins.length / n;
      const avgWinR =
        wins.length > 0
          ? wins.reduce((s, r) => s + r.realized_r, 0) / wins.length
          : 0;
      const avgLossR =
        losses.length > 0
          ? Math.abs(losses.reduce((s, r) => s + r.realized_r, 0) / losses.length)
          : 0;

      const netR = list.reduce((s, r) => s + r.realized_r, 0);
      const avgR = netR / n;
      const expectancyR = winRate * avgWinR - (losses.length / n) * avgLossR;

      let cumR = 0;
      let peakR = 0;
      let maxDD = 0;
      for (const r of list) {
        cumR += r.realized_r;
        if (cumR > peakR) peakR = cumR;
        const dd = peakR - cumR;
        if (dd > maxDD) maxDD = dd;
      }

      return {
        count: n,
        winRatePct: Number((winRate * 100).toFixed(1)),
        avgR: Number(avgR.toFixed(2)),
        expectancyR: Number(expectancyR.toFixed(2)),
        netR: Number(netR.toFixed(2)),
        maxDrawdownR: Number(maxDD.toFixed(2)),
      };
    }

    return {
      overall: summarize(closed),
      byVerdict: {
        CONFIRMED: summarize(closed.filter((r) => r.verdict === "CONFIRMED")),
        CONFLICT: summarize(closed.filter((r) => r.verdict === "CONFLICT")),
        BLOCKED: summarize(closed.filter((r) => r.verdict === "BLOCKED")),
      },
    };
  }

  function renderDebateMetrics(rows, containerId = "debate-metrics-card") {
    const el = document.getElementById(containerId);
    if (!el) return;

    const { overall, byVerdict } = computeSignalMetrics(rows);
    const sampleTag = overall.count < 100 ? " (Forward-test sample)" : "";

    const overallEl = el.querySelector("#dm-overall");
    const verdictEl = el.querySelector("#dm-by-verdict");

    if (overallEl) {
      overallEl.textContent =
        overall.count === 0
          ? "No closed signals yet"
          : `N=${overall.count}${sampleTag} | WR=${overall.winRatePct}% | AvgR=${overall.avgR} | ExpR=${overall.expectancyR} | MaxDD=${overall.maxDrawdownR}R`;
    }

    if (verdictEl) {
      const lines = ["CONFIRMED", "CONFLICT", "BLOCKED"].map((v) => {
        const m = byVerdict[v];
        return `${v}: n=${m.count}, WR=${m.winRatePct ?? "-"}%, ExpR=${m.expectancyR ?? "-"}`;
      });
      verdictEl.textContent = lines.join(" | ");
    }
  }

  global.AkamaiDebateMetrics = {
    computeSignalMetrics,
    renderDebateMetrics,
  };
})(window);