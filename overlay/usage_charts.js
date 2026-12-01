/* Calendar and chart calculations shared by the dashboard and its tests. */
(() => {
  "use strict";

  const pieColors = ["#984a34", "#526d59", "#a76e2b", "#61769d", "#8b607e", "#587e7b", "#80654b"];
  const otherColor = "#8b806e";

  function readDay(value) {
    if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith("0000")) {
      throw new RangeError("Expected an ISO calendar date");
    }
    const date = new Date(value + "T00:00:00.000Z");
    if (!Number.isFinite(date.getTime()) || dayKey(date) !== value) {
      throw new RangeError("Invalid calendar date");
    }
    return date;
  }

  function dayKey(date) {
    return date.toISOString().slice(0, 10);
  }

  function firstDay(kind, date) {
    switch (kind) {
      case "week":
        date.setUTCDate(date.getUTCDate() - (date.getUTCDay() + 6) % 7);
        break;
      case "month":
        date.setUTCDate(1);
        break;
      case "year":
        date.setUTCMonth(0, 1);
        break;
      default:
        throw new RangeError("Unknown calendar period");
    }
    return date;
  }

  function advance(kind, date, steps) {
    switch (kind) {
      case "week":
        date.setUTCDate(date.getUTCDate() + 7 * steps);
        break;
      case "month":
        date.setUTCMonth(date.getUTCMonth() + steps);
        break;
      case "year":
        date.setUTCFullYear(date.getUTCFullYear() + steps);
        break;
    }
    return date;
  }

  function dateLabel(date) {
    return date.getUTCFullYear() + "年" + (date.getUTCMonth() + 1) + "月" + date.getUTCDate() + "日";
  }

  function period(kind, anchor, today) {
    const selected = readDay(anchor);
    const now = readDay(today);
    const start = firstDay(kind, new Date(selected > now ? now : selected));
    const last = advance(kind, new Date(start), 1);
    last.setUTCDate(last.getUTCDate() - 1);
    const year = start.getUTCFullYear() + "年";
    const label = kind === "week" ? dateLabel(start) + " – " + dateLabel(last)
      : kind === "month" ? year + (start.getUTCMonth() + 1) + "月" : year;
    return {start: dayKey(start), end: last < now ? dayKey(last) : today, label};
  }

  function shift(kind, anchor, steps) {
    return dayKey(advance(kind, firstDay(kind, readDay(anchor)), steps));
  }

  function buckets(kind, days) {
    if (kind !== "year") {
      return days.map(day => ({
        id: day.date, start: day.date, end: day.date, label: dateLabel(readDay(day.date)),
        has_records: day.has_records, rows: day.rows,
      }));
    }

    const months = new Map();
    for (const day of days) {
      const id = day.date.slice(0, 7);
      if (!months.has(id)) {
        const date = readDay(day.date);
        const label = date.getUTCFullYear() + "年" + (date.getUTCMonth() + 1) + "月";
        months.set(id, {id, start: day.date, end: day.date, label, has_records: false, rows: []});
      }
      const month = months.get(id);
      month.end = day.date;
      month.has_records ||= day.has_records;
      for (const row of day.rows) month.rows.push(row);
    }
    return [...months.values()];
  }

  function pieSlices(rows, groupBy = "source", limit = 5) {
    const byModel = groupBy === "model";
    const groups = new Map();
    for (const row of rows) {
      const id = byModel ? row.model : row.source_id;
      if (typeof id !== "string" || !id || !Number.isFinite(row.tokens) || row.tokens <= 0) continue;
      if (!groups.has(id)) {
        const color = !byModel && typeof row.color === "string" && /^#[\da-f]{6}$/i.test(row.color)
          ? row.color.toLowerCase() : null;
        const label = !byModel && typeof row.source_name === "string" && row.source_name ? row.source_name : id;
        groups.set(id, {id, label, value: 0, color, other: false});
      }
      groups.get(id).value += row.tokens;
    }
    const ranked = [...groups.values()].sort((a, b) => b.value - a.value ||
      a.label.localeCompare(b.label, "zh-CN") || a.id.localeCompare(b.id));
    const total = ranked.reduce((sum, slice) => sum + slice.value, 0);
    if (!Number.isFinite(total) || total === 0) return [];

    const shown = ranked.slice(0, limit);
    const rest = ranked.slice(limit);
    const used = new Set(rest.length ? [otherColor] : []);
    for (const [index, slice] of shown.entries()) {
      if (!slice.color || used.has(slice.color)) {
        slice.color = pieColors.find(color => !used.has(color)) || pieColors[index % pieColors.length];
      }
      used.add(slice.color);
      slice.share = slice.value / total;
    }
    if (rest.length) {
      const value = rest.reduce((sum, slice) => sum + slice.value, 0);
      shown.push({id: null, label: "其他", value, color: otherColor, share: value / total, other: true});
    }
    return shown;
  }

  function pieGradient(slices) {
    if (!slices.length) return "none";
    let end = 0;
    const stops = slices.map((slice, index) => {
      const start = end;
      end = index === slices.length - 1 ? 100 : Math.min(100, start + slice.share * 100);
      return slice.color + " " + start + "% " + end + "%";
    });
    return "conic-gradient(" + stops.join(", ") + ")";
  }

  function linePoints(values, width, height, padding = 10) {
    const valid = value => Number.isFinite(value) && value >= 0;
    const largest = Math.max(0, ...values.filter(valid)) || 1;
    const xInset = Math.min(width / 2, Math.max(0, typeof padding === "number" ? padding : padding.x));
    const yInset = Math.min(height / 2, Math.max(0, typeof padding === "number" ? padding : padding.y));
    const step = values.length > 1 ? (width - 2 * xInset) / (values.length - 1) : 0;
    return values.map((value, index) => valid(value) ? {
      x: values.length === 1 ? width / 2 : xInset + index * step,
      y: height - yInset - value / largest * (height - 2 * yInset),
    } : null);
  }

  const charts = {period, shift, buckets, pieSlices, pieGradient, linePoints};
  globalThis.UsageCharts = charts;
  if (typeof module === "object" && module.exports) module.exports = charts;
})();
