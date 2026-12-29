// Types of server.js, for the account server's tests (apps/tracker/tests/
// hub-store-wire.test.ts imports the service). The service itself is plain
// CommonJS without a build step; this file only describes what it exports.
import type { Server } from "node:http";

/** A reply as it comes off the wire: '+' simple string, '-' error, ':' integer, '$' bulk, '*' array. */
export interface Reply {
  t: "+" | "-" | ":" | "$" | "*";
  v: string | number | null | Reply[];
}

export interface RedisAddress {
  host: string;
  port: number;
  password: string | null;
  db: number;
}

export interface RedisClientOptions {
  host: string;
  port: number;
  password?: string | null;
  db?: number;
  connectTimeoutMs?: number;
  commandTimeoutMs?: number;
  log?: (message: string) => void;
}

/** What the service needs of its Redis: the real client, or anything with these. */
export interface RedisLike {
  ready: boolean;
  call(args: string[]): Promise<Reply>;
  transaction(commands: string[][]): Promise<Reply>;
}

export interface HubStoreServerOptions {
  redis: RedisLike;
  token: string;
  log?: (message: string) => void;
  maxBodyBytes?: number;
  maxPipeline?: number;
  /** The key prefixes this instance serves; `["dm1:"]` unless told otherwise. */
  keyPrefixes?: string[];
}

export class Refused extends Error {}
export class StoreDown extends Error {}
export class RedisCommandError extends Error {}
export class RespReader {
  push(chunk: Buffer): void;
  read(): Reply | undefined;
}
export class RedisClient implements RedisLike {
  ready: boolean;
  constructor(options: RedisClientOptions);
  call(args: string[]): Promise<Reply>;
  transaction(commands: string[][]): Promise<Reply>;
  close(): void;
}

export function createHubStoreServer(options: HubStoreServerOptions): { server: Server; close(): Promise<void> };
export function encodeCommand(args: string[]): Buffer;
export function parseRedisUrl(url: string): RedisAddress;
/** The namespaces from HUB_STORE_KEY_PREFIXES: `["dm1:"]` when absent or blank, null when unusable. */
export function parseKeyPrefixes(text: string | undefined): string[] | null;
export function makeCommandPlanner(keyPrefixes: string[]): (command: string, args: string[]) => { key: string; commands: string[][] } | null;
export const COMMANDS: Readonly<Record<string, { key: number; min: number; max: number }>>;
export const KEY_PREFIX: string;
