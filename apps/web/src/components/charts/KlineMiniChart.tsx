import { QueryNotice } from "@/components/layout/WorkspaceState";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import * as echarts from "echarts/core";
import { BarChart, CandlestickChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  MarkLineComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { ECharts, SeriesOption } from "echarts";
import { Loader2 } from "lucide-react";
import { fetchBars } from "@/lib/workbench-api";
import type { ForecastOverlay } from "@/lib/forecast";
import type { Bar } from "@/lib/types";
import { useAppearance } from "@/lib/appearance";

echarts.use([
  BarChart,
  CandlestickChart,
  LineChart,
  GridComponent,
  MarkLineComponent,
  TooltipComponent,
  CanvasRenderer,
]);

interface KlineMiniChartProps {
  symbol: string;
  timeframe?: string;
  limit?: number;
  height?: number;
  showMA?: boolean;
  showBollinger?: boolean;
  forecast?: ForecastOverlay;
  savedBars?: Bar[];
}

function formatDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso.slice(0, 10);
  return date.toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
}

function computeMA(closes: number[], period: number): (number | null)[] {
  return closes.map((_, i) => {
    if (i < period - 1) return null;
    let sum = 0;
    for (let j = i - period + 1; j <= i; j++) sum += closes[j];
    return +(sum / period).toFixed(3);
  });
}

function computeBollinger(closes: number[], period = 20, mult = 2) {
  const upper: (number | null)[] = [];
  const lower: (number | null)[] = [];
  for (let i = 0; i < closes.length; i++) {
    if (i < period - 1) {
      upper.push(null);
      lower.push(null);
      continue;
    }
    const slice = closes.slice(i - period + 1, i + 1);
    const mean = slice.reduce((a, b) => a + b, 0) / period;
    const variance = slice.reduce((a, b) => a + (b - mean) ** 2, 0) / period;
    const std = Math.sqrt(variance);
    upper.push(+(mean + mult * std).toFixed(3));
    lower.push(+(mean - mult * std).toFixed(3));
  }
  return { upper, lower };
}

const MOVING_AVERAGES = [
  { period: 5, name: "5 日均线", color: "--chart-ma-short" },
  { period: 10, name: "10 日均线", color: "--chart-ma-medium" },
  { period: 20, name: "20 日均线", color: "--chart-ma-long" },
] as const;

export function KlineMiniChart({
  symbol,
  timeframe = "1d",
  limit = 60,
  height = 220,
  showMA = true,
  showBollinger = false,
  forecast,
  savedBars,
}: KlineMiniChartProps) {
  const appearance = useAppearance();
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ECharts | null>(null);
  const visibilityRef = useRef<HTMLDivElement>(null);
  const [shouldLoad, setShouldLoad] = useState(false);

  useEffect(() => {
    const element = visibilityRef.current;
    if (!element) return;
    if (!("IntersectionObserver" in window)) {
      setShouldLoad(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setShouldLoad(true);
          observer.disconnect();
        }
      },
      { rootMargin: "240px 0px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const barsQuery = useQuery({
    queryKey: ["bars", symbol, timeframe, limit],
    queryFn: ({ signal }) => fetchBars(symbol, timeframe, limit, signal),
    enabled: shouldLoad && savedBars === undefined && Boolean(symbol.trim()),
    retry: false,
    staleTime: 5 * 60_000,
    gcTime: 30 * 60_000,
  });

  const bars = savedBars ?? barsQuery.data?.bars;
  const hasBars = Boolean(bars?.length);
  useEffect(() => {
    if (!hasBars) return;
    return () => {
      chartRef.current?.dispose();
      chartRef.current = null;
    };
  }, [hasBars]);

  const overlays = useMemo(() => {
    if (!bars?.length) return null;
    const closes = bars.map((b: Bar) => b.close);
    const ma5 = showMA ? computeMA(closes, 5) : [];
    const ma10 = showMA ? computeMA(closes, 10) : [];
    const ma20 = showMA ? computeMA(closes, 20) : [];
    const boll = showBollinger ? computeBollinger(closes) : null;
    return { ma5, ma10, ma20, boll };
  }, [bars, showMA, showBollinger]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container || !bars?.length || !overlays) return;

    const chart = chartRef.current ??= echarts.init(container, undefined, { renderer: "canvas" });
    const palette = getComputedStyle(container);
    const textColor = palette.color;
    const lineColor = palette.borderTopColor;
    const up = palette.getPropertyValue("--market-up").trim();
    const down = palette.getPropertyValue("--market-down").trim();
    const categories = bars.map((bar: Bar) => formatDate(bar.timestamp));
    const values = bars.map((bar: Bar) => [bar.open, bar.close, bar.low, bar.high]);
    const volumes = bars.map((bar: Bar) => ({
      value: bar.volume,
      itemStyle: {
        color: bar.close >= bar.open ? up : down, opacity: 0.5,
      },
    }));

    const series: SeriesOption[] = [
      {
        name: symbol,
        type: "candlestick",
        data: values,
        itemStyle: {
          color: up,
          color0: down,
          borderColor: up,
          borderColor0: down,
        },
        markLine: forecast?.bars.length ? {
          silent: true,
          symbol: "none",
          lineStyle: { color: "#3b82f6", type: "dashed", width: 1 },
          data: [{ xAxis: bars.length - 1 }],
          label: { formatter: "预测→", position: "insideStartTop", fontSize: 11, color: "#3b82f6" },
        } : undefined,
      },
    ];

    if (showMA) {
      for (const { period, name, color } of MOVING_AVERAGES) {
        series.push({
          name,
          type: "line",
          data: overlays[`ma${period}`],
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 1, color: palette.getPropertyValue(color).trim() },
          z: 1,
        });
      }
    }

    if (showBollinger && overlays.boll) {
      series.push({
        name: "布林上轨",
        type: "line",
        data: overlays.boll.upper,
        showSymbol: false,
        lineStyle: { width: 0.8, color: textColor, type: "dashed" },
        z: 0,
      });
      series.push({
        name: "布林下轨",
        type: "line",
        data: overlays.boll.lower,
        showSymbol: false,
        lineStyle: { width: 0.8, color: textColor, type: "dashed" },
        areaStyle: { color: "rgba(148,163,184,0.06)" },
        z: 0,
      });
    }

    // Forecast overlay
    if (forecast?.bars.length) {
      const histLen = bars.length;
      const fcBars = forecast.bars;
      for (const fb of fcBars) {
        categories.push(formatDate(fb.timestamp));
      }

      // Extend candlestick data with forecast bars (different color)
      // ECharts candlestick uses "-" for empty slots (null causes crash)
      const fcValues = fcBars.map((fb) => [fb.open, fb.close, fb.low, fb.high]);
      series.push({
        name: "预测 K 线",
        type: "candlestick",
        data: [
          ...Array(histLen).fill("-"),
          ...fcValues,
        ],
        itemStyle: {
          color: "rgba(220,38,38,0.45)",
          color0: "rgba(22,163,74,0.45)",
          borderColor: "rgba(220,38,38,0.7)",
          borderColor0: "rgba(22,163,74,0.7)",
        },
        z: 2,
      });

      // Confidence band
      if (forecast.upperBand?.length && forecast.lowerBand?.length) {
        const upperData = [...Array(histLen).fill(null), ...forecast.upperBand];
        const lowerData = [...Array(histLen).fill(null), ...forecast.lowerBand];
        series.push({
          name: "置信上界",
          type: "line",
          data: upperData,
          showSymbol: false,
          lineStyle: { width: 0.6, color: "#3b82f6", type: "dashed" },
          z: 0,
        });
        series.push({
          name: "置信下界",
          type: "line",
          data: lowerData,
          showSymbol: false,
          lineStyle: { width: 0.6, color: "#3b82f6", type: "dashed" },
          areaStyle: { color: "rgba(59,130,246,0.06)" },
          z: 0,
        });
      }

      // Forecast divider line
      const fcVolumes = fcBars.map((fb) => ({
        value: fb.volume,
        itemStyle: { color: "rgba(59,130,246,0.3)", opacity: 1 },
      }));
      volumes.push(...fcVolumes);
    }

    series.push({
      name: "成交量",
      type: "bar",
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: volumes,
    });

    chart.setOption({
      animation: false,
      grid: [
        { left: 8, right: 64, top: 16, height: "58%", outerBoundsMode: "auto" },
        { left: 8, right: 64, top: "72%", height: "18%", outerBoundsMode: "auto" },
      ],
      axisPointer: { link: [{ xAxisIndex: [0, 1] }] },
      tooltip: {
        trigger: "axis",
        renderMode: "richText",
        confine: true,
        formatter: (params: { dataIndex: number } | { dataIndex: number }[]) => {
          const point = Array.isArray(params) ? params[0] : params;
          if (!point) return "";
          const index = point.dataIndex;
          const bar = bars[index] ?? forecast?.bars[index - bars.length];
          if (!bar) return "";
          const date = categories[index];
          const label = index >= bars.length ? `${date}（预测）` : date;
          return [
            label,
            `开盘 ${bar.open}    收盘 ${bar.close}`,
            `最高 ${bar.high}    最低 ${bar.low}`,
            `成交量 ${bar.volume.toLocaleString("zh-CN")}`,
            ...MOVING_AVERAGES.flatMap(({ name, period }) => {
              const value = overlays[`ma${period}`][index];
              return value == null ? [] : [`${name} ${value}`];
            }),
            ...(overlays.boll?.upper[index] != null ? [`布林上轨 ${overlays.boll.upper[index]}    布林下轨 ${overlays.boll.lower[index]}`] : []),
            ...(forecast?.upperBand?.[index - bars.length] != null && forecast?.lowerBand?.[index - bars.length] != null
              ? [`置信上界 ${forecast.upperBand[index - bars.length]}    置信下界 ${forecast.lowerBand[index - bars.length]}`] : []),
          ].join("\n");
        },
        backgroundColor: palette.backgroundColor,
        borderColor: lineColor,
        textStyle: { color: textColor },
        axisPointer: { type: "cross" },
      },
      xAxis: [
        {
          type: "category",
          data: categories,
          boundaryGap: true,
          axisLine: { onZero: false, lineStyle: { color: lineColor } },
          splitLine: { show: false },
          axisLabel: { show: false },
        },
        {
          type: "category",
          gridIndex: 1,
          data: categories,
          boundaryGap: true,
          axisLine: { onZero: false, lineStyle: { color: lineColor } },
          axisTick: { show: false },
          splitLine: { show: false },
          axisLabel: { show: false },
        },
      ],
      yAxis: [
        {
          scale: true,
          position: "right",
          splitArea: { show: false },
          axisLabel: { fontSize: 11, color: textColor },
          splitLine: { lineStyle: { color: lineColor } },
        },
        {
          scale: true,
          gridIndex: 1,
          splitNumber: 2,
          axisLabel: { show: false },
          axisLine: { show: false },
          axisTick: { show: false },
          splitLine: { show: false },
        },
      ],
      series,
    }, true);

    const onResize = () => chart.resize();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(onResize);
    if (observer) observer.observe(container);
    else window.addEventListener("resize", onResize);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", onResize);
    };
  }, [bars, overlays, symbol, showMA, showBollinger, forecast, shouldLoad, appearance]);

  if (!shouldLoad) {
    return (
      <div
        ref={visibilityRef}
        className="flex items-center justify-center rounded-md border bg-muted/10 px-3 text-xs text-muted-foreground"
        style={{ height: 80 }}
      >
        滚动到此处加载 {symbol} K 线
      </div>
    );
  }

  if (!savedBars && barsQuery.isLoading) {
    return (
      <div
        ref={visibilityRef}
        className="flex items-center justify-center rounded-md border bg-muted/20 text-xs text-muted-foreground"
        style={{ height }}
      >
        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
        加载 K 线…
      </div>
    );
  }

  if (!savedBars && barsQuery.isError && !bars?.length) {
    return <QueryNotice title="行情加载失败" error={barsQuery.error} retry={() => void barsQuery.refetch()} />;
  }

  if (!bars?.length) {
    return (
      <div
        ref={visibilityRef}
        className="flex items-center justify-center rounded-md border bg-muted/20 px-3 text-xs text-muted-foreground"
        style={{ height: 80 }}
      >
        暂无 {symbol} 行情数据
      </div>
    );
  }

  return (
    <div ref={visibilityRef} className="overflow-hidden rounded-md border bg-background">
      <div className="border-b px-2 py-1 text-xs text-muted-foreground">
        {symbol} · {timeframe === "1d" ? "日线" : timeframe} · {bars.length} 根
        {showMA && <span className="ml-2 inline-flex flex-wrap gap-2">
          {MOVING_AVERAGES.map(({ period, name, color }) => <span key={period} title={name} style={{ color: `var(${color})` }}>MA{period}</span>)}
        </span>}
        {forecast?.bars.length ? (
          <span className="ml-2 text-blue-500">
            + {forecast.model} 预测 {forecast.bars.length} 根
            {forecast.qualityStatus === "experimental"
              ? " · 研究辅助，非交易信号"
              : ""}
          </span>
        ) : null}
        {!savedBars && barsQuery.data?.provider_name ? ` · ${barsQuery.data.provider_name}` : ""}
      </div>
      {!savedBars && barsQuery.isError ? <QueryNotice title="行情更新失败，正在显示上次读取的数据" error={barsQuery.error} retry={() => void barsQuery.refetch()} /> : null}
      <div ref={containerRef} className="kline-canvas" style={{ width: "100%", height }} />
    </div>
  );
}
