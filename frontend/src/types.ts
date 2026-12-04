/**
 * Type definitions for the ADB File Explorer API
 */

export type FileType = 'file' | 'directory' | 'link' | 'unknown';

export type DeviceState = 'device' | 'offline' | 'unauthorized' | 'no permissions' | 'unknown';

export interface Device {
  id: string;
  model: string | null;
  state: DeviceState;
  product: string | null;
  transport_id: string | null;
  usb?: string | null;
  connection?: 'usb' | 'wifi' | null;
  /** Negotiated USB speed reported by the phone, e.g. 'high-speed' (USB 2.0) */
  usb_speed?: string | null;
  /** Fastest USB speed the phone supports, e.g. 'super-speed-plus' */
  usb_max_speed?: string | null;
}

export interface FileEntry {
  name: string;
  path: string;
  type: FileType;
  size: number | null;
  permissions: string | null;
  owner: string | null;
  group: string | null;
  modified: string | null;
  link_target: string | null;
}

export interface FileListResponse {
  path: string;
  entries: FileEntry[];
  parent: string | null;
  total: number;
  offset: number;
  has_more: boolean;
}

export interface OperationResult {
  success: boolean;
  message: string;
  path: string | null;
}

export interface DeviceStorageInfo {
  total: number;
  used: number;
  available: number;
  mount_point: string;
}

export interface ConnectionInfo {
  transport: 'usb' | 'wifi';
  usb_path: string | null;
  usb_speed: string | null;
  usb_speed_label: string | null;
  usb_speed_bps: number | null;
  usb_max_speed: string | null;
  usb_max_speed_label: string | null;
  usb_controller: string | null;
  usb_functions: string | null;
  usb_voltage_mv: number | null;
  usb_current_ma: number | null;
  power_source: string | null;
  battery_level: number | null;
  battery_status: string | null;
  battery_temp_c: number | null;
  manufacturer: string | null;
  model: string | null;
  android_version: string | null;
  sdk: number | null;
  adb_version: string | null;
}

// Local filesystem types
export interface LocalEntry {
  name: string;
  path: string;
  type: 'file' | 'directory';
  size?: number | null;
}

export interface LocalListResponse {
  path: string;
  parent: string | null;
  entries: LocalEntry[];
}

/** A transfer the backend ran (or is running) since it started — see GET .../files/transfers */
export interface ServerTransfer {
  transfer_id: string;
  device_id: string;
  direction: 'push' | 'pull';
  name: string;
  local_path: string | null;
  remote_path: string | null;
  status: 'active' | 'completed' | 'failed' | 'cancelled';
  error: string | null;
  resumed_from?: number;
  progress?: number;
  speed_bps?: number;
  bytes_transferred?: number;
  total_size?: number | null;
  current_file?: string | null;
  files_completed?: number | null;
  files_total?: number | null;
  attempt?: number;
  max_attempts?: number;
}

/** A single-file transfer that stopped early; its partial file is kept so it can resume */
export interface InterruptedTransfer {
  ticket: string;
  device_id: string;
  direction: 'push' | 'pull';
  name: string;
  local_path: string;
  remote_path: string;
  total_size: number;
  bytes_done: number;
  updated_at: number;
}
