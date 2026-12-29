const paths = {
  refresh: 'M20 4v6h-6M4 20v-6h6M4 10a8 8 0 0 1 15-2l1 2M4 14l1 2a8 8 0 0 0 15-2',
  book: 'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
  alert: 'M12 3 2 21h20L12 3Zm0 6v5m0 3v.2',
  plus: 'M12 5v14M5 12h14',
  folder: 'M3 18V5a1 1 0 0 1 1-1h6l2 3h7a1 1 0 0 1 1 1v2M3 19l3-8h16l-3 9H4Z',
  person: 'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM4 21v-2c0-6 16-6 16 0v2',
  down: 'm6 9 6 6 6-6',
  arrow: 'M4 12h16m-7-7 7 7-7 7',
  receipt: 'M5 3l3 2 4-2 4 2 3-2v18l-3-2-4 2-4-2-3 2ZM9 10h6m-6 4h4',
  shield: 'M12 2 3.5 5.5V11Q4 18 12 22q8-4 8.5-11V5.5ZM8.5 12l2.5 2.5 5-5',
  calendar: 'M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM7 3v4m10-4v4M3 10h18M8 15h3',
  copy: 'M9 9h12v12H9zM5 15H3V3h12v2',
  close: 'm6 6 12 12M6 18 18 6',
  check: 'm4 12 5 5L20 6',
  info: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM12 11v5m0-9v.5',
  file: 'M14 2H5v20h14V7l-5-5Zm0 0v6h5M9 12h6m-6 4h4',
}

export function Icon({ name, size = 18 }: { name: keyof typeof paths; size?: number }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]} />
  </svg>
}
