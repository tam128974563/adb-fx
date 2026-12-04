/**
 * Human-readable labels for the USB speeds Linux/Android report in
 * /sys/class/udc/<udc>/current_speed and maximum_speed.
 */
const USB_SPEEDS: Record<string, { label: string; rate: string; rank: number }> = {
  'low-speed': { label: 'USB 1.0', rate: '1.5 Mbps', rank: 1 },
  'full-speed': { label: 'USB 1.1', rate: '12 Mbps', rank: 2 },
  'high-speed': { label: 'USB 2.0', rate: '480 Mbps', rank: 3 },
  'super-speed': { label: 'USB 3.2 Gen 1', rate: '5 Gbps', rank: 4 },
  'super-speed-plus': { label: 'USB 3.2 Gen 2', rate: '10 Gbps', rank: 5 },
};

export interface UsbSpeedInfo {
  label: string;
  rate: string;
  /** Present when the phone supports a faster link than it negotiated. */
  maxLabel?: string;
  maxRate?: string;
}

export function describeUsbSpeed(current: string | null, max: string | null): UsbSpeedInfo | null {
  const cur = current ? USB_SPEEDS[current] : undefined;
  if (!cur) return null;
  const mx = max ? USB_SPEEDS[max] : undefined;
  if (mx && mx.rank > cur.rank) {
    return { label: cur.label, rate: cur.rate, maxLabel: mx.label, maxRate: mx.rate };
  }
  return { label: cur.label, rate: cur.rate };
}
