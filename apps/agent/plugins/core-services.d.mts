import type { ToolParameters } from '../tools/parameters.mjs';

export const CORE_SERVICES_VERSION: 1;
export interface CoreServiceResult {
  content: Array<{ type: string; text?: string; [key: string]: unknown }>;
  details: { result?: unknown; envelope: Record<string, unknown>; [key: string]: unknown };
}
export interface CoreServices {
  readonly version: 1;
  readonly workspace: Readonly<{ workspace_id: string; workspace_root: string; session_id: string }>;
  readonly commands: readonly (keyof ToolParameters)[];
  call<K extends keyof ToolParameters>(command: K, parameters: ToolParameters[K], options: { key: string }): Promise<CoreServiceResult>;
}
export interface CoreServiceScope {
  service: CoreServices;
  receipts(): unknown[];
  close(): Promise<void>;
}
export function createCoreServices(options: {
  tools: any[];
  workspaceId: string;
  plugin: { id: string; digest: string };
  effect: 'read' | 'external_write';
  api: any;
  context: any;
  beforeCall: (call: any, api: any, context: any) => Promise<void>;
  afterCall: (name: string, response: CoreServiceResult, context: any) => Promise<void>;
}): CoreServiceScope;
