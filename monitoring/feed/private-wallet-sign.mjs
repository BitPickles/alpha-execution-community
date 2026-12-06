// Local signature computation for Phase 3 captured requests.
import aster from "./node_modules/ccxt/js/src/aster.js";
import hyperliquid from "./node_modules/ccxt/js/src/hyperliquid.js";
import ccxtPackage from "./node_modules/ccxt/package.json" with { type: "json" };

const zeroAddress = "0x" + "0".repeat(40);
const address = /^0x[0-9a-f]{40}$/;
const secret = /^0x[0-9a-f]{64}$/;
const maxBytes = 4096;

function invalid() {
  throw new Error("wallet_signature_rejected");
}

function derive(client, input) {
  if (!secret.test(input.secret) || !address.test(input.user) || !address.test(input.signer)
      || input.user === zeroAddress || input.signer === zeroAddress
      || client.ethGetAddressFromPrivateKey(input.secret).toLowerCase() !== input.signer) invalid();
}

function sign(input) {
  if (ccxtPackage.version !== "4.5.85" || typeof input !== "object" || input === null) invalid();
  const {venue, secret: privateKey, user, message, action, nonce} = input;
  if (venue === "aster") {
    if (typeof message !== "string" || !/^[\x21-\x7e]{1,2048}$/.test(message)
        || user === input.signer) invalid();
    const client = new aster({privateKey, walletAddress: user});
    derive(client, input);
    const domain = {name: "AsterSignTransaction", version: "1", chainId: 1666, verifyingContract: zeroAddress};
    const types = {Message: [{name: "msg", type: "string"}]};
    return client.signMessage(client.ethEncodeStructuredData(domain, types, {msg: message}), privateKey);
  }
  // CCXT 4.5.85 pads the action nonce using the current 11-hex-digit epoch width.
  if (venue !== "hyperliquid" || !Number.isSafeInteger(nonce) || nonce < 2 ** 40 || nonce >= 2 ** 44
      || typeof action !== "object" || action === null || !["order", "cancel"].includes(action.type)) invalid();
  const client = new hyperliquid({privateKey, walletAddress: user, options: {sandboxMode: false}});
  derive(client, input);
  const {r, s, v} = client.signL1Action(action, nonce);
  return {r: "0x" + r.slice(2).padStart(64, "0"), s: "0x" + s.slice(2).padStart(64, "0"), v};
}

try {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > maxBytes) invalid();
    chunks.push(chunk);
  }
  process.stdout.write(JSON.stringify(sign(JSON.parse(Buffer.concat(chunks).toString("utf8")))));
} catch {
  process.stderr.write("wallet_signature_rejected\n");
  process.exitCode = 1;
}
