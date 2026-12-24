import { createHash, randomBytes, scrypt, timingSafeEqual } from "node:crypto";
import type { Config } from "@netlify/functions";
import { and, eq, gt, lte } from "drizzle-orm";
import { db } from "../../db/index.js";
import { sessions, users } from "../../db/schema.js";

const publicUser = { id: users.id, email: users.email, name: users.name, role: users.role };
const sessionLifetimeMs = 7 * 24 * 60 * 60 * 1000;

function reply(body: unknown, status = 200) {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

function derivePasswordHash(password: string, salt: Buffer): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    scrypt(password, salt, 64, { N: 32768, r: 8, p: 3, maxmem: 64 * 1024 * 1024 }, (error, hash) => {
      if (error) reject(error);
      else resolve(hash);
    });
  });
}

function hashToken(token: string) {
  return createHash("sha256").update(token).digest("hex");
}

async function handleSession(req: Request) {
  const token = /^Bearer ([A-Za-z0-9_-]{43})$/i.exec(req.headers.get("authorization") ?? "")?.[1];
  if (!token) return reply({ detail: "Sign in to continue" }, 401);

  const tokenHash = hashToken(token);
  if (req.method === "DELETE") {
    await db.delete(sessions).where(eq(sessions.tokenHash, tokenHash));
    return new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } });
  }

  const [user] = await db.select(publicUser).from(sessions)
    .innerJoin(users, eq(sessions.userId, users.id))
    .where(and(eq(sessions.tokenHash, tokenHash), gt(sessions.expiresAt, new Date()))).limit(1);
  return user ? reply({ user }) : reply({ detail: "Sign in to continue" }, 401);
}

async function authenticate(req: Request, signingUp: boolean) {
  const body = await req.json().catch(() => null);
  const email = typeof body?.email === "string" ? body.email.trim().toLowerCase() : "";
  const password = typeof body?.password === "string" ? body.password : "";
  const name = typeof body?.name === "string" ? body.name.trim() : "";

  if (email.length > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    return reply({ detail: "Enter a valid email address" }, 400);
  }
  if (!password || password.length > 1024 || (signingUp && password.length < 6)) {
    return reply({ detail: signingUp ? "Enter a password with 6 to 1024 characters" : "Enter your password" }, 422);
  }
  if (signingUp && (!name || [...name].length > 60)) {
    return reply({ detail: "Enter a name with 1 to 60 characters" }, 422);
  }

  const token = randomBytes(32).toString("base64url");
  const session = { tokenHash: hashToken(token), expiresAt: new Date(Date.now() + sessionLifetimeMs) };

  if (signingUp) {
    const salt = randomBytes(16);
    const hash = await derivePasswordHash(password, salt);
    const passwordHash = `${salt.toString("hex")}:${hash.toString("hex")}`;
    const user = await db.transaction(async (tx) => {
      const [created] = await tx.insert(users).values({ email, name, passwordHash })
        .onConflictDoNothing({ target: users.email }).returning(publicUser);
      if (!created) return undefined;
      await tx.insert(sessions).values({ ...session, userId: created.id });
      return created;
    });
    return user ? reply({ token, user }, 201) : reply({ detail: "Email is already registered" }, 409);
  }

  const [account] = await db.select({ ...publicUser, passwordHash: users.passwordHash })
    .from(users).where(eq(users.email, email)).limit(1);
  const [salt, expectedHash] = account
    ? account.passwordHash.split(":").map((part) => Buffer.from(part, "hex"))
    : [Buffer.alloc(16), Buffer.alloc(64)];
  const actualHash = await derivePasswordHash(password, salt);
  if (!timingSafeEqual(actualHash, expectedHash) || !account) {
    return reply({ detail: "Invalid email or password" }, 401);
  }

  const { id, name: accountName, role } = account;
  await db.transaction(async (tx) => {
    await tx.delete(sessions).where(and(eq(sessions.userId, id), lte(sessions.expiresAt, new Date())));
    await tx.insert(sessions).values({ ...session, userId: id });
  });
  return reply({ token, user: { id, email: account.email, name: accountName, role } });
}

export default async function auth(req: Request) {
  const path = new URL(req.url).pathname.replace(/\/$/, "");
  const sessionRequest = path === "/api/auth/session";
  const allowedMethods = sessionRequest ? ["GET", "DELETE"] : ["POST"];
  if (!allowedMethods.includes(req.method)) {
    return new Response(null, { status: 405, headers: { Allow: allowedMethods.join(", ") } });
  }

  try {
    if (sessionRequest) return await handleSession(req);
    return await authenticate(req, path === "/api/auth/signup");
  } catch {
    console.error("Authentication request failed");
    return reply({ detail: "Sign-in service is temporarily unavailable. Try again shortly." }, 503);
  }
}

export const config: Config = {
  path: ["/api/auth/signup", "/api/auth/login", "/api/auth/session"],
  rateLimit: { windowLimit: 30, windowSize: 60, aggregateBy: ["ip", "domain"] },
};
