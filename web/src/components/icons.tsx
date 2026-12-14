const paths = {
  layers: "m2 7 10-5 10 5-10 5L2 7Zm0 5 10 5 10-5M2 17l10 5 10-5",
  box: "m3 6 9-4 9 4v11l-9 5-9-5V6Zm0 0 9 5 9-5m-9 5v11",
  play: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM10 7l7 5-7 5V7Z",
  message: "M7 18 3 22v-6a2 2 0 0 1-1-2V5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H9l-2 2ZM7 9h.1M12 9h.1M17 9h.1",
  dollar: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 5v14m3-10c-2-3-8-2-6 1 1 2 7 1 6 4-1 3-5 2-7 1",
  shield: "M12 22c6-3 9-6 9-11V5l-9-3-9 3v6c0 5 3 8 9 11ZM8 12l3 3 5-6",
  arrow: "M3 12h17m-6-6 6 6-6 6",
  bell: "M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9m-4 13a2 2 0 0 1-4 0",
  user: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM5 19a7 7 0 0 1 14 0m-7-7a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z",
  refresh: "M20 7A9 9 0 0 0 4 9m16-6v4h-4M4 17a9 9 0 0 0 16-2m-16 6v-4h4",
  calendar: "M4 5h16v16H4V5Zm0 5h16M8 3v4m8-4v4m-4 6v5m-2-4 2-1",
  latency: "M3 7l4-4 6 6-4 4-6-6Zm10 6 7 7m-3-8 4 4m-9 1 4 4",
  search: "M10 17a7 7 0 1 0 0-14 7 7 0 0 0 0 14Zm5-2 6 6",
  check: "M21 10a9 9 0 1 1-5-6m-9 7 4 4 9-11",
  ring: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Z",
  code: "M8 6l-6 6 6 6m8-12 6 6-6 6M14 3l-4 18",
  robot: "M7 6h10l3 3v10H4V9l3-3Zm5 0V2m-9 9H1v5h2m18-5h2v5h-2M9 11v2m6-2v2",
  spark: "M12 2v20M2 12h20M5 5l14 14M19 5 5 19m7-15L8 20m12-12L4 16",
  infinity: "M12 12c-3-6-9-6-9 0s6 6 9 0 9-6 9 0-6 6-9 0Z",
  download: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4m4-5 5 5 5-5M12 15V3",
};

export function Icon({ name, size = 22 }: { name: keyof typeof paths; size?: number }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

export function LogoMark() {
  return <svg className="brand-mark" width="34" height="32" viewBox="0 0 34 32" fill="none" aria-hidden="true">
    <defs><linearGradient id="logo" x2="0%" y2="100%"><stop stopColor="#04eeea" /><stop offset="1" stopColor="#079fe2" /></linearGradient></defs>
    <path d="M4 27 16 6a2 2 0 0 1 4 0l10 20" stroke="url(#logo)" strokeWidth="6" strokeLinecap="round" />
    <path d="m10 24 17 0" stroke="#05b8c4" strokeWidth="5" strokeLinecap="round" />
  </svg>;
}
