import { useState, useEffect, useRef, useMemo } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { Button } from '../components/ui/Button';
import { Card } from '../components/ui/Card';
import DatePicker from '../components/ui/DatePicker';
// Recharts for charts
import {
  ResponsiveContainer,
  AreaChart as ReAreaChart,
  Area,
  XAxis,
  YAxis,
  Tooltip,
  Legend,
  CartesianGrid,
} from 'recharts';

const BOARD_PAGE_SIZE = 50;

// Fill every day in [start, end] with zeros where no data exists
function fillDateRange(dataMap, startDate, endDate) {
  const result = [];
  if (!startDate || !endDate) return Object.values(dataMap).sort((a,b)=>a.date.localeCompare(b.date));
  const cur = new Date(startDate + 'T00:00:00');
  const end = new Date(endDate + 'T00:00:00');
  while (cur <= end) {
    const iso = localIso(cur);
    result.push(dataMap[iso] || { date: iso, sent: 0, totalOpens: 0, uniqueOpens: 0, totalReplies: 0, totalClicks: 0, uniqueClicks: 0 });
    cur.setDate(cur.getDate() + 1);
  }
  return result;
}

function localIso(dt) {
  return `${dt.getFullYear()}-${String(dt.getMonth()+1).padStart(2,'0')}-${String(dt.getDate()).padStart(2,'0')}`;
}

function buildPresets(serverToday) {
  const t = serverToday || new Date();
  const todayStr = localIso(t);
  const d = (offset) => { const dt = new Date(t); dt.setDate(dt.getDate() + offset); return localIso(dt); };
  const monday = (dt) => { const x = new Date(dt); const day = x.getDay(); x.setDate(x.getDate() - (day === 0 ? 6 : day - 1)); return x; };
  const lastWeekEnd = new Date(monday(t)); lastWeekEnd.setDate(lastWeekEnd.getDate() - 1);
  const lastWeekStart = localIso(monday(lastWeekEnd));
  const lastMonthStart = localIso(new Date(t.getFullYear(), t.getMonth() - 1, 1));
  const lastMonthEnd = localIso(new Date(t.getFullYear(), t.getMonth(), 0));
  return [
    { label: 'Last 7 Days',  start: d(-6),          end: todayStr },
    { label: 'Last Week',    start: lastWeekStart,  end: localIso(lastWeekEnd) },
    { label: 'Last 30 Days', start: d(-29),         end: todayStr },
    { label: 'Last Month',   start: lastMonthStart, end: lastMonthEnd },
    { label: 'Last 90 Days', start: d(-89),         end: todayStr },
  ];
}

export default function Analytics() {
  // campaigns picked for the chart/KPIs (ids as strings, like the chips below)
  const [selected, setSelected] = useState([]);
  const [campaignQuery, setCampaignQuery] = useState('');
  const [options, setOptions] = useState([]);
  const [error, setError] = useState(null);
  const [summary, setSummary] = useState([]);
  const [board, setBoard] = useState({ items: [], total: 0, page: 1, page_size: BOARD_PAGE_SIZE });
  const [boardPage, setBoardPage] = useState(1);
  const [boardSort, setBoardSort] = useState('sent');
  const [boardSearch, setBoardSearch] = useState('');
  const [boardQuery, setBoardQuery] = useState('');
  const [serverToday, setServerToday] = useState(null);

  const [presets, setPresets] = useState(() => buildPresets(new Date()));
  const [activePreset, setActivePreset] = useState('Last 7 Days');
  const defaultRange = presets.find(p => p.label === 'Last 7 Days') || presets[0];
  const [startDate, setStartDate] = useState(defaultRange.start);
  const [endDate, setEndDate] = useState(defaultRange.end);

  // state for whether each series should be hidden
  const [hideSeries, setHideSeries] = useState({
    sent: false,
    totalOpens: false,
    uniqueOpens: false,
    totalReplies: false,
    totalClicks: false,
    uniqueClicks: false,
  });
  // initialize hide flags for any series that are all zero; run only once when data arrives
  const initializedRef = useRef(false);
  const [zoomRange, setZoomRange] = useState({ start: 0, end: 0 });
  const activeChartIdxRef = useRef(null);
  const chartContainerRef = useRef(null);

  const selectedIds = useMemo(() => selected.map(c => String(c.id)), [selected]);
  const selectedKey = selectedIds.join(',');

  useEffect(() => {
    (async () => {
      try {
        const offsetData = await api.get('/settings/time-offset').catch(() => ({ time_offset_days: 0 }));
        // compute server today using offset
        const off = parseInt(offsetData.time_offset_days || 0, 10);
        const t = new Date();
        t.setDate(t.getDate() + off);
        setServerToday(t);
        // Rebuild presets using server time
        const newPresets = buildPresets(t);
        setPresets(newPresets);
        const last7 = newPresets.find(p => p.label === 'Last 7 Days') || newPresets[0];
        setStartDate(last7.start);
        setEndDate(last7.end);
        setActivePreset('Last 7 Days');
      } catch (e) {
        setError('Failed to load analytics');
      }
    })();
  }, []);

  // Campaign picker: server-side search keeps the option list bounded.
  useEffect(() => {
    const timer = setTimeout(() => {
      const params = new URLSearchParams({ limit: '20' });
      if (campaignQuery.trim()) params.set('search', campaignQuery.trim());
      api.get(`/campaigns/options?${params}`)
        .then(rows => setOptions(rows))
        .catch(() => setOptions([]));
    }, 250);
    return () => clearTimeout(timer);
  }, [campaignQuery]);

  useEffect(() => {
    const timer = setTimeout(() => { setBoardQuery(boardSearch.trim()); setBoardPage(1); }, 250);
    return () => clearTimeout(timer);
  }, [boardSearch]);

  // Chart/KPI data: one row per day, aggregated in SQL.
  useEffect(() => {
    if (!startDate || !endDate) return undefined;
    const controller = new AbortController();
    const params = new URLSearchParams({ start_date: startDate, end_date: endDate });
    selectedIds.forEach(id => params.append('campaign_id', id));
    api.get(`/analytics/summary?${params}`, { signal: controller.signal })
      .then(rows => { if (!controller.signal.aborted) setSummary(rows); })
      .catch(e => { if (e.name !== 'AbortError') setSummary([]); });
    return () => controller.abort();
  }, [startDate, endDate, selectedKey]);

  // Campaign table: paginated server-side, so the payload is bounded.
  useEffect(() => {
    if (!startDate || !endDate) return undefined;
    const controller = new AbortController();
    const params = new URLSearchParams({
      start_date: startDate,
      end_date: endDate,
      page: String(boardPage),
      page_size: String(BOARD_PAGE_SIZE),
      sort: boardSort,
    });
    if (boardQuery) params.set('search', boardQuery);
    selectedIds.forEach(id => params.append('campaign_id', id));
    api.get(`/analytics/campaigns?${params}`, { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setBoard(data); })
      .catch(e => {
        if (e.name !== 'AbortError') {
          setBoard({ items: [], total: 0, page: 1, page_size: BOARD_PAGE_SIZE });
        }
      });
    return () => controller.abort();
  }, [startDate, endDate, selectedKey, boardPage, boardSort, boardQuery]);

  const applyPreset = (preset) => {
    setActivePreset(preset.label);
    setStartDate(preset.start);
    setEndDate(preset.end);
  };

  // aggregate server-side daily rows for the chart
  const chartData = useMemo(() => {
    const dailyMap = {};
    summary.forEach(row => {
      const d = row.date;
      if (!dailyMap[d]) {
        dailyMap[d] = { date: d, sent: 0, totalOpens: 0, uniqueOpens: 0, totalReplies: 0, totalClicks: 0, uniqueClicks: 0 };
      }
      dailyMap[d].sent        += row.sent;
      dailyMap[d].totalOpens  += row.total_opens;
      dailyMap[d].uniqueOpens += row.unique_opens;
      dailyMap[d].totalReplies+= row.total_replies;
      dailyMap[d].totalClicks += row.total_clicks;
      dailyMap[d].uniqueClicks+= row.unique_clicks;
    });
    return fillDateRange(dailyMap, startDate, endDate);
  }, [summary, startDate, endDate]);

  // series metadata for chart and legend
  const seriesList = [
    { key: 'sent', name: 'Sent', stroke: 'rgba(59,130,246,0.8)', fill: 'rgba(59,130,246,0.4)' },
    { key: 'totalOpens', name: 'Total Opens', stroke: 'rgba(234,179,8,0.8)', fill: 'rgba(234,179,8,0.4)' },
    { key: 'uniqueOpens', name: 'Unique Opens', stroke: 'rgba(16,185,129,0.8)', fill: 'rgba(16,185,129,0.4)' },
    { key: 'totalReplies', name: 'Total Replies', stroke: 'rgba(45,212,191,0.8)', fill: 'rgba(45,212,191,0.4)' },
    { key: 'totalClicks', name: 'Total Clicks', stroke: 'rgba(234,88,12,0.8)', fill: 'rgba(234,88,12,0.4)' },
    { key: 'uniqueClicks', name: 'Unique Clicks', stroke: 'rgba(236,72,153,0.8)', fill: 'rgba(236,72,153,0.4)' },
  ];

  // once chartData is computed, initialize hide state for any all-zero series (only first time)
  useEffect(() => {
    if (!initializedRef.current && chartData.length > 0 && chartData.some(d => seriesList.some(s => d[s.key] > 0))) {
      const newHide = {};
      seriesList.forEach(s => {
        newHide[s.key] = chartData.every(d => d[s.key] === 0);
      });
      setHideSeries(prev => ({ ...prev, ...newHide }));
      initializedRef.current = true;
    }
  }, [chartData]);

  // Reset zoom when chartData changes (new date range selected)
  useEffect(() => {
    setZoomRange({ start: 0, end: Math.max(0, chartData.length - 1) });
  }, [chartData]);

  // Attach wheel listener with passive:false so we can preventDefault
  useEffect(() => {
    const el = chartContainerRef.current;
    if (!el) return;
    const onWheel = (e) => {
      e.preventDefault();
      setZoomRange(prev => {
        const len = chartData.length;
        if (len <= 2) return prev;
        const windowSize = prev.end - prev.start + 1;
        const pivot = activeChartIdxRef.current ?? Math.floor((prev.start + prev.end) / 2);
        const factor = e.deltaY < 0 ? 0.75 : 1.35;
        const newSize = Math.max(3, Math.min(len, Math.round(windowSize * factor)));
        const pivotRatio = windowSize > 1 ? (pivot - prev.start) / (windowSize - 1) : 0.5;
        let newStart = Math.round(pivot - pivotRatio * (newSize - 1));
        let newEnd = newStart + newSize - 1;
        if (newStart < 0) { newStart = 0; newEnd = newSize - 1; }
        if (newEnd >= len) { newEnd = len - 1; newStart = Math.max(0, len - newSize); }
        return { start: newStart, end: newEnd };
      });
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [chartData]);

  const displayData = chartData.slice(zoomRange.start, zoomRange.end + 1);
  const handleChartMouseMove = (state) => {
    if (state?.activeTooltipIndex != null)
      activeChartIdxRef.current = zoomRange.start + state.activeTooltipIndex;
  };

  const toggleSeries = key => {
    setHideSeries(prev => ({ ...prev, [key]: !prev[key] }));
  };

  // calculate totals for selected range
  const rangeSent = chartData.reduce((a,d)=>a+d.sent,0);
  const rangeReplies = chartData.reduce((a,d)=>a+d.totalReplies,0);
  const rangeClicks = chartData.reduce((a,d)=>a+d.totalClicks,0);
  const replyRateRange = rangeSent > 0 ? Math.round((rangeReplies / rangeSent) * 100) : 0;
  const clickRateRange = rangeSent > 0 ? Math.round((rangeClicks / rangeSent) * 100) : 0;

  // Format x-axis dates short
  const formatXDate = (d) => {
    if (!d) return '';
    const parts = d.split('-');
    return `${parseInt(parts[1])}/${parseInt(parts[2])}`;
  };

  const boardLastPage = Math.max(1, Math.ceil(board.total / BOARD_PAGE_SIZE));

  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-8 space-y-6">
      <h1 className="text-2xl font-semibold mb-4">Analytics</h1>
      {error && <div className="text-red-600">{error}</div>}

      {/* KPI cards */}
      <div className="flex flex-wrap gap-4 mb-4">
        <Card className="p-4">
          <div className="text-sm text-gray-500">Total Sent</div>
          <div className="text-2xl font-bold">{rangeSent}</div>
        </Card>
        <Card className="p-4">
          <div className="text-sm text-gray-500">Reply Rate</div>
          <div className="text-2xl font-bold">{replyRateRange}%</div>
        </Card>
        <Card className="p-4">
          <div className="text-sm text-gray-500">Click Rate</div>
          <div className="text-2xl font-bold">{clickRateRange}%</div>
        </Card>
      </div>

      {/* Date range presets */}
      <div className="flex flex-wrap items-center gap-2">
        {presets.map(p => (
          <button
            key={p.label}
            onClick={() => applyPreset(p)}
            className={`px-3 py-1.5 text-xs font-medium rounded-full border transition-colors ${
              activePreset === p.label
                ? 'bg-teal-500 text-white border-teal-500'
                : 'bg-white text-gray-600 border-gray-300 hover:border-teal-300 hover:bg-teal-50'
            }`}
          >
            {p.label}
          </button>
        ))}
        <button
          onClick={() => setActivePreset('custom')}
          className={`px-3 py-1.5 text-xs font-medium rounded-full border transition-colors ${
            activePreset === 'custom'
              ? 'bg-teal-500 text-white border-teal-500'
              : 'bg-white text-gray-600 border-gray-300 hover:border-teal-300 hover:bg-teal-50'
          }`}
        >
          Custom
        </button>
      </div>

      {activePreset === 'custom' && (
        <div className="flex items-center gap-4">
          <label className="text-sm flex items-center gap-1">From <DatePicker value={startDate} onChange={v => { setStartDate(v); setActivePreset('custom'); }} /></label>
          <label className="text-sm flex items-center gap-1">To <DatePicker value={endDate} onChange={v => { setEndDate(v); setActivePreset('custom'); }} /></label>
        </div>
      )}

      {/* timeline area chart — scroll to zoom, centered on hovered day */}
      <Card className="p-4">
        <div ref={chartContainerRef} style={{ width: '100%', height: 290 }}>
          <ResponsiveContainer>
            <ReAreaChart data={displayData} onMouseMove={handleChartMouseMove} margin={{ top: 20, right: 30, left: 0, bottom: 20 }}>
              <XAxis dataKey="date" tick={{ fontSize: 11 }} tickFormatter={formatXDate} />
              <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
              <Tooltip wrapperStyle={{ zIndex: 1000 }} />
              <CartesianGrid strokeDasharray="3 3" />
              {seriesList.map(s => (
                <Area
                  key={s.key}
                  name={s.name}
                  type="monotone"
                  dataKey={s.key}
                  stroke={s.stroke}
                  fill={s.fill}
                  hide={hideSeries[s.key]}
                />
              ))}
              <Legend
                verticalAlign="bottom"
                align="center"
                content={() => (
                  <div className="flex flex-wrap justify-center gap-3 mt-2">
                    {seriesList.map(s => (
                      <span
                        key={s.key}
                        onClick={() => toggleSeries(s.key)}
                        className={`flex items-center gap-1 cursor-pointer select-none text-xs transition-opacity ${hideSeries[s.key] ? 'opacity-40' : ''}`}
                      >
                        <span className="inline-block w-2.5 h-2.5 rounded-sm" style={{ background: s.stroke }} />
                        {s.name}
                      </span>
                    ))}
                  </div>
                )}
              />
            </ReAreaChart>
          </ResponsiveContainer>
        </div>
      </Card>
      <div className="flex flex-col lg:flex-row items-start lg:items-center gap-4">
        <div className="flex-1">
          <label htmlFor="campaign-search" className="sr-only">Campaigns</label>
          <div className="flex items-center gap-2">
            <input
              id="campaign-search"
              value={campaignQuery}
              onChange={e => setCampaignQuery(e.target.value)}
              placeholder="Search campaigns to include"
              className="border rounded px-2 py-1 text-sm w-64"
            />
            <select
              value=""
              onChange={e => {
                const id = e.target.value;
                const chosen = options.find(c => String(c.id) === id);
                if (chosen && !selectedIds.includes(id)) {
                  setSelected([...selected, { id: String(chosen.id), name: chosen.name }]);
                  setBoardPage(1);
                }
                setCampaignQuery('');
              }}
              className="border rounded px-2 py-1 text-sm"
              aria-label="Add campaign"
            >
              <option value="">Add a campaign…</option>
              {options
                .filter(c => !selectedIds.includes(String(c.id)))
                .map(c => (
                  <option key={c.id} value={c.id}>{c.name}</option>
                ))}
            </select>
          </div>
          {selected.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-2">
              {selected.map(camp => (
                <span
                  key={camp.id}
                  className="inline-flex items-center bg-gray-200 rounded-full px-2 py-0.5 text-sm"
                >
                  {camp.name}
                  <button
                    className="ml-1 text-gray-500 hover:text-gray-700"
                    onClick={() => { setSelected(selected.filter(x => x.id !== camp.id)); setBoardPage(1); }}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>
        <div className="flex items-center gap-2">
          <input
            value={boardSearch}
            onChange={e => setBoardSearch(e.target.value)}
            placeholder="Filter table"
            className="border rounded px-2 py-1 text-sm w-48"
            aria-label="Filter campaign table"
          />
          <select
            value={boardSort}
            onChange={e => { setBoardSort(e.target.value); setBoardPage(1); }}
            className="border rounded px-2 py-1 text-sm"
            aria-label="Sort campaign table"
          >
            <option value="sent">Most sent</option>
            <option value="replies">Most replies</option>
            <option value="clicks">Most clicks</option>
            <option value="name">Name</option>
          </select>
        </div>
      </div>

      {board.total === 0 ? (
        <Card>
          No campaign activity in this range.
        </Card>
      ) : (
        <>
          <Card className="overflow-auto">
            <table className="w-full table-auto border-collapse">
              <thead>
                <tr>
                  <th>Name</th>
                  <th className="text-center">Leads</th>
                  <th className="text-center">Sent</th>
                  <th className="text-center">Pending</th>
                  <th className="text-center">Progress</th>
                  <th className="text-center">Replies</th>
                  <th className="text-center">Reply Rate</th>
                  <th className="text-center">Open Rate</th>
                  <th className="text-center">Click Rate</th>
                </tr>
              </thead>
              <tbody>
                {board.items.map(c => {
                  const sent = c.sent || 0;
                  const denom = (c.all_time_sent || 0) + (c.pending || 0);
                  const progress = denom > 0 ? Math.round(((c.all_time_sent || 0) / denom) * 100) : 0;
                  const replyRate = sent > 0 ? Math.round((c.replies || 0) / sent * 100) : 0;
                  const openRate = sent > 0 ? Math.round((c.total_opens || 0) / sent * 100) : 0;
                  const clickRate = sent > 0 ? Math.round((c.total_clicks || 0) / sent * 100) : 0;
                  return (
                    <tr key={c.campaign_id} className="hover:bg-gray-50">
                      <td className="py-2">
                        <Link to={`/campaigns/${c.campaign_id}#analytics`} className="text-teal-500">
                          {c.campaign_name}
                        </Link>
                      </td>
                      <td className="py-2 text-center font-mono">{c.leads || 0}</td>
                      <td className="py-2 text-center font-mono">{sent}</td>
                      <td className="py-2 text-center font-mono">{c.pending || 0}</td>
                      <td className="py-2 text-center">
                        <div className="bg-gray-200 h-2 rounded overflow-hidden mx-auto w-32">
                          <div className="bg-teal-500 h-2" style={{width: `${progress}%`}} />
                        </div>
                        <div className="text-xs mt-1">{progress}%</div>
                      </td>
                      <td className="py-2 text-center font-mono">{c.replies || 0}</td>
                      <td className="py-2 text-center">
                        <div className="bg-gray-200 h-2 rounded overflow-hidden mx-auto w-24">
                          <div className="bg-teal-500 h-2" style={{width: `${replyRate}%`}} />
                        </div>
                        <div className="text-xs mt-1">{replyRate}%</div>
                      </td>
                      <td className="py-2 text-center">{openRate}%</td>
                      <td className="py-2 text-center">{clickRate}%</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </Card>

          {boardLastPage > 1 && (
            <div className="flex items-center gap-3">
              <Button variant="outline" size="sm" disabled={boardPage <= 1} onClick={() => setBoardPage(p => Math.max(1, p - 1))}>
                Previous
              </Button>
              <span className="text-sm text-gray-600">
                {(boardPage - 1) * BOARD_PAGE_SIZE + 1}–{Math.min(boardPage * BOARD_PAGE_SIZE, board.total)} of {board.total}
              </span>
              <Button variant="outline" size="sm" disabled={boardPage >= boardLastPage} onClick={() => setBoardPage(p => p + 1)}>
                Next
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
