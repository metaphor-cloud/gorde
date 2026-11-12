// verify a base64 P1363 ECDSA signature produced by gorde against the vector public key
import { webcrypto as crypto } from 'node:crypto';
import { readFileSync } from 'node:fs';
const [,, vectorsPath, message, sigB64] = process.argv;
const v = JSON.parse(readFileSync(vectorsPath, 'utf8'));
const key = await crypto.subtle.importKey('jwk', v.public_jwk, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify']);
const ok = await crypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, key, Buffer.from(sigB64, 'base64'), new TextEncoder().encode(message));
console.log(ok ? 'OK' : 'FAIL'); process.exit(ok ? 0 : 1);
