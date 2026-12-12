"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {period, shift, buckets, pieSlices, pieGradient, linePoints,
  tokenComposition, activity, activityRange, heatBands, heatLevel} = require("../overlay/usage_charts.js");

test("a Monday-based week crosses year boundaries and current week ends on server today", () => {
  assert.deepEqual(period("week", "2025-12-31", "2026-01-02"), {
    start: "2025-12-29",
    end: "2026-01-02",
    label: "2025年12月29日 – 2026年1月4日",
  });
  assert.equal(period("week", "2025-12-31", "2026-02-02").end, "2026-01-04");
  assert.equal(shift("week", "2026-01-01", 1), "2026-01-05");
  assert.equal(shift("week", "2026-01-01", -1), "2025-12-22");
});

test("calendar months retain leap days, and shifts move from the period start", () => {
  assert.deepEqual(period("month", "2024-02-29", "2024-03-05"), {
    start: "2024-02-01", end: "2024-02-29", label: "2024年2月",
  });
  assert.equal(period("month", "2025-02-28", "2025-03-01").end, "2025-02-28");
  assert.equal(shift("month", "2024-03-31", -1), "2024-02-01");
  assert.equal(shift("month", "2025-12-31", 1), "2026-01-01");
  assert.throws(() => period("month", "2025-02-30", "2025-03-01"), RangeError);
});

test("year periods span January through December unless clipped to today", () => {
  assert.deepEqual(period("year", "2024-12-31", "2025-03-02"), {
    start: "2024-01-01", end: "2024-12-31", label: "2024年",
  });
  assert.deepEqual(period("year", "2026-01-01", "2025-03-02"), {
    start: "2025-01-01", end: "2025-03-02", label: "2025年",
  });
  assert.equal(shift("year", "2024-02-29", 1), "2025-01-01");
});

test("monthly buckets preserve measured zero, missing records, and partial month bounds", () => {
  const zero = {tokens: 0};
  const usage = {tokens: 24};
  const days = [
    {date: "2025-01-30", has_records: false, rows: []},
    {date: "2025-01-31", has_records: true, rows: [zero]},
    {date: "2025-02-01", has_records: false, rows: []},
    {date: "2025-02-02", has_records: false, rows: []},
    {date: "2025-03-01", has_records: true, rows: [usage]},
  ];
  assert.deepEqual(buckets("year", days), [
    {id: "2025-01", start: "2025-01-30", end: "2025-01-31", label: "2025年1月", has_records: true, rows: [zero]},
    {id: "2025-02", start: "2025-02-01", end: "2025-02-02", label: "2025年2月", has_records: false, rows: []},
    {id: "2025-03", start: "2025-03-01", end: "2025-03-01", label: "2025年3月", has_records: true, rows: [usage]},
  ]);
  assert.deepEqual(buckets("month", days).slice(0, 2), [
    {id: "2025-01-30", start: "2025-01-30", end: "2025-01-30", label: "2025年1月30日", has_records: false, rows: []},
    {id: "2025-01-31", start: "2025-01-31", end: "2025-01-31", label: "2025年1月31日", has_records: true, rows: [zero]},
  ]);
});

test("a source pie aggregates totals, keeps colors distinct, and includes the entire tail", () => {
  const rows = [
    {source_id: "a", source_name: "A", model: "One", tokens: 6, color: "#ABCDEF"},
    {source_id: "a", source_name: "A", model: "Two", tokens: 4},
    {source_id: "b", source_name: "B", model: "One", tokens: 5, color: "#abcdef"},
    {source_id: "c", source_name: "C", model: "One", tokens: 3},
    {source_id: "d", source_name: "D", model: "Two", tokens: 2},
    {source_id: "e", source_name: "E", model: "Zero", tokens: 0},
  ];
  const sources = pieSlices(rows, "source", 2);
  assert.deepEqual(sources.map(({id, label, value, share, other}) => [id, label, value, share, other]), [
    ["a", "A", 10, 0.5, false],
    ["b", "B", 5, 0.25, false],
    [null, "其他", 5, 0.25, true],
  ]);
  assert.equal(sources[0].color, "#abcdef");
  assert.equal(new Set(sources.map(slice => slice.color)).size, 3);
  assert.match(pieGradient(sources), /^conic-gradient\(#abcdef 0% 50%, .+ 50% 75%, .+ 75% 100%\)$/);

  const models = pieSlices(rows, "model");
  assert.deepEqual(models.map(({label, value}) => [label, value]), [["One", 14], ["Two", 6]]);
  assert.equal(new Set(models.map(slice => slice.color)).size, 2);
  assert.notEqual(pieSlices([{source_id: "unknown", color: "url(unsafe)", tokens: 1}])[0].color, "url(unsafe)");
  assert.deepEqual(pieSlices([{source_id: "a", tokens: 0}, {source_id: "b", tokens: -3}]), []);
  assert.equal(pieGradient([]), "none");
});

test("line positions align with point cells and distinguish gaps from zero values", () => {
  assert.deepEqual(linePoints([0, null, 8, 4], 80, 70, {x: 10, y: 5}), [
    {x: 10, y: 65}, null, {x: 50, y: 5}, {x: 70, y: 35},
  ]);
  assert.deepEqual(linePoints([0], 80, 70), [{x: 40, y: 60}]);
  assert.deepEqual(linePoints([1], 80, 70), [{x: 40, y: 10}]);
  assert.deepEqual(linePoints([undefined, -1, null], 80, 70), [null, null, null]);
  assert.deepEqual(linePoints([], 80, 70), []);
});

test("cache reads stay within input and only confirmed splits count as fresh", () => {
  const rows = [
    {tokens:100, input:90, output:10, cached_input:80},
    {tokens:20, input:10, output:10, cached_input:0},
    {tokens:60, input:45, output:15},
    {tokens:25, input:20, output:5, cached_input:21},
    {tokens:10, input:10, output:10}, {tokens:2, input:null, output:null},
  ];
  const summary = tokenComposition(rows);
  assert.deepEqual(summary.parts, {cached:80, fresh:20, unknownInput:65, output:40, unsplit:12});
  assert.equal(summary.total, 217);
  assert.equal(Object.values(summary.parts).reduce((a,b)=>a+b), summary.total);
  assert.equal(summary.verifiedRows,2);
  assert.equal(summary.splitRows,4);
  assert.equal(summary.cacheShare,0.8);
});

test("unknown input composition is distinct from measured zero cache reads", () => {
  assert.equal(tokenComposition([{tokens:5,input:5,output:0}]).cacheShare,null);
  assert.equal(tokenComposition([{tokens:5,input:5,output:0,cached_input:0}]).cacheShare,0);
  assert.equal(tokenComposition([{tokens:0,input:0,output:0,cached_input:0}]).cacheShare,null);
  assert.equal(tokenComposition([{tokens:2.5}]),null);
  assert.equal(tokenComposition([{tokens:Number.MAX_SAFE_INTEGER},{tokens:1}]),null);
});

function sampleDays(today, length) {
  const end = Date.parse(today);
  return Array.from({length}, (_,i) => ({
    date:new Date(end-(length-1-i)*86400000).toISOString().slice(0,10),rows:[],
  }));
}

test("daily means skip gaps, include zero, and compare two equal periods through yesterday", () => {
  const days = sampleDays("2026-12-12",90);
  for (const [index,tokens] of [[-16,999],[-15,20],[-9,0],[-8,15],[-2,25],[-1,1000]]) {
    days.at(index).rows.push({source_id:"a",model:"x",tokens});
  }
  days.at(-1).rows.push({source_id:"b",model:"x",tokens:2000},{source_id:"a",model:"y",tokens:50});
  const stats=activity(days,"a","x");
  assert.equal(stats.recorded,6);
  assert.equal(stats.average,2059/6);
  assert.deepEqual(stats.peak,{date:"2026-12-12",value:1000});
  assert.equal(stats.prior.average,10);
  assert.equal(stats.recent.average,20);
  assert.equal(stats.change,1);
  assert.equal(stats.values.at(-9).value,0);
  assert.equal(stats.values.at(-10).value,null);
  assert.equal(activity(days).peak.value,3050);
  assert.equal(activity(days,"b","y").average,null);
});

test("annual view compares 30-day means with no fabricated growth on a zero baseline", () => {
  const days=sampleDays("2024-12-31",365);
  const row=tokens=>({tokens,source_id:"codex",model:"demo"});
  days.at(-61).rows.push(row(0));
  days.at(-31).rows.push(row(120));
  days.at(-1).rows.push(row(120));
  const stats=activity(days);
  assert.equal(stats.span,30);
  assert.equal(stats.change,null);
  assert.equal(stats.peak.date,"2024-12-31");
  days.at(-61).rows=[row(240)];
  assert.equal(activity(days).change,-0.5);
  assert.equal(activity(days,"unknown").peak,null);
});

test("heatmap covers 90 or 365 consecutive dates once with Monday at the top", () => {
  for (const end of ["2024-02-29","2025-01-01","2026-12-12","2027-01-03"]) {
    for (const length of [90,365]) {
      const days=sampleDays(end,length);
      const span=activityRange(end,length);
      assert.equal(span.start,days[0].date);
      assert.equal(span.end,end);
      const bands=heatBands(activity(days).values);
      assert.equal(bands.length,length===365?2:1);
      assert.deepEqual(bands.flatMap(b=>b.cells.map(c=>c.date)),days.map(d=>d.date));
      for (const band of bands) {
        assert.ok(band.width<=27);
        assert.equal(new Set(band.cells.map(c=>c.x*7+c.y)).size,band.cells.length);
        for (const c of band.cells) assert.equal(c.y,(new Date(c.date).getUTCDay()+6)%7);
      }
    }
  }
  assert.deepEqual([null,0,1,25,50,100].map(v=>heatLevel(v,100)),[-1,0,1,2,3,4]);
  assert.throws(()=>activityRange("2026-12-12",400), RangeError);
});
