#!/usr/bin/env node

import packageMetadata from "./package.json" with { type: "json" };
import { resolve } from "node:path";
import { createRelayServer } from "./server.mjs";
import { RelayStore } from "./store.mjs";

const { command, options } = parseArguments(process.argv.slice(2));

if (command === "--version") {
  process.stdout.write(`CoRAgent Relay ${packageMetadata.version}\n`);
} else if (command === "serve") {
  const relay = createRelayServer({
    statePath: required(options, "state"),
    listenHost: options.listen ?? "127.0.0.1",
    port: integer(options.port ?? "8788", "--port"),
    publicUrl: required(options, "public-url"),
  });
  const address = await relay.start();
  process.stdout.write(`CoRAgent Link Relay listening on ${typeof address === "string" ? address : `${address.address}:${address.port}`}\n`);
  let stopping = false;
  const stop = async () => {
    if (stopping) return;
    stopping = true;
    await relay.close();
  };
  for (const signal of ["SIGINT", "SIGTERM"]) {
    process.once(signal, () => void stop().catch((error) => {
      process.stderr.write(`CoRAgent Link Relay shutdown error: ${error?.message || error}\n`);
      process.exitCode = 1;
    }));
  }
} else if (command === "enrollment-create") {
  const store = new RelayStore(required(options, "state"));
  try {
    const result = store.createEnrollment({ ttlSeconds: integer(options.ttl ?? "600", "--ttl") });
    process.stdout.write(`${JSON.stringify({ ok: true, ...result })}\n`);
  } finally {
    store.close();
  }
} else if (command === "host-list") {
  const store = new RelayStore(required(options, "state"));
  try {
    process.stdout.write(`${JSON.stringify({ ok: true, hosts: store.listHosts() })}\n`);
  } finally {
    store.close();
  }
} else if (command === "host-revoke") {
  const store = new RelayStore(required(options, "state"));
  try {
    const result = store.revokeHost(required(options, "host-id"));
    process.stdout.write(`${JSON.stringify({ ok: true, ...result })}\n`);
  } finally {
    store.close();
  }
} else if (command === "host-rotate") {
  const store = new RelayStore(required(options, "state"));
  try {
    const result = store.rotateHostToken(required(options, "host-id"));
    process.stdout.write(`${JSON.stringify({ ok: true, ...result })}\n`);
  } finally {
    store.close();
  }
} else if (command === "prune") {
  const store = new RelayStore(required(options, "state"));
  try {
    const result = store.prune();
    process.stdout.write(`${JSON.stringify({ ok: true, ...result })}\n`);
  } finally {
    store.close();
  }
} else {
  usage();
  process.exitCode = 2;
}

function parseArguments(arguments_) {
  const words = [...arguments_];
  const command = words.shift();
  let normalized = command;
  if (command === "enrollment" && words[0] === "create") {
    words.shift();
    normalized = "enrollment-create";
  } else if (command === "host" && ["list", "revoke", "rotate"].includes(words[0])) {
    normalized = `host-${words.shift()}`;
  }
  const options = {};
  while (words.length > 0) {
    const option = words.shift();
    if (!option?.startsWith("--")) throw new Error(`unexpected argument: ${option}`);
    const value = words.shift();
    if (!value || value.startsWith("--")) throw new Error(`${option} requires a value`);
    options[option.slice(2)] = value;
  }
  return { command: normalized, options };
}

function required(options, name) {
  const value = options[name];
  if (!value) throw new Error(`--${name} is required`);
  return name === "state" ? resolve(value) : value;
}

function integer(value, label) {
  const parsed = Number(value);
  if (!Number.isInteger(parsed)) throw new Error(`${label} must be an integer`);
  return parsed;
}

function usage() {
  process.stderr.write(
    "Usage:\n" +
      "  coragent-relay serve --state <relay.db> --public-url <https://relay.example> [--listen 127.0.0.1] [--port 8788]\n" +
      "  coragent-relay enrollment create --state <relay.db> [--ttl 600]\n",
  );
}
