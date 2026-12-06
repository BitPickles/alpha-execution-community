import http from "node:http";
import {parseArgs} from "node:util";
import {Server} from "@modelcontextprotocol/sdk/server/index.js";
import {StdioServerTransport} from "@modelcontextprotocol/sdk/server/stdio.js";
import {CallToolRequestSchema, ErrorCode, ListToolsRequestSchema, McpError} from "@modelcontextprotocol/sdk/types.js";

const {values} = parseArgs({options: {port: {type: "string", default: "8913"}}});
const port = Number(values.port);
const token = process.env.ALPHA_OPERATIONS_TOKEN;
if (!Number.isInteger(port) || port < 1 || port > 65535 || !/^alpha_ops_[0-9a-f]{64}$/.test(token ?? "")) {
  process.stderr.write("请使用 Dashboard「Agent 接入」生成的本机连接配置。\n");
  process.exit(2);
}

const failures = {
  400: ["INVALID_ARGUMENTS", "参数无效，请核对该工具公布的输入格式。"],
  401: ["CONNECTION_UNAUTHORIZED", "连接无效或已撤销，请本人在「系统 → Agent 接入」核对连接。"],
  403: ["SCOPE_REQUIRED", "此连接未获此项权限，可由本人在「系统 → Agent 接入」管理。"],
  404: ["NOT_FOUND", "本工作区未找到所选工具或记录，请重新读取目录。"],
  405: ["UNSUPPORTED_METHOD", "当前入口不支持这项操作。"],
  409: ["CONFLICT", "记录或请求已变化。请先读取当前版本，再处理这次请求。"],
  413: ["REQUEST_TOO_LARGE", "请求过大，请使用工具限定的输入范围。"],
  422: ["INVALID_ARGUMENTS", "输入字段或取值不符合该工具的契约。"],
  429: ["RATE_LIMITED", "当前操作过于频繁，可稍后复核。"],
  503: ["SOURCE_UNAVAILABLE", "需要的工作台数据暂时不可用，可稍后读取。"],
};
const knownReasons = new Map([
  ["凭据已换代，请从此账户重新读取凭据目录和版本。", "CREDENTIAL_CHANGED"],
  ["按原交易组查询需要传入交易进度中的 source_revision。", "SOURCE_REVISION_REQUIRED"],
  ["该保存请求已用于其他内容，请重新保存。", "REQUEST_ID_CONFLICT"],
  ["策略状态或版本已变化，请打开当前版本。", "REVISION_CONFLICT"],
  ["所选凭据不在这个账户中。", "CREDENTIAL_NOT_FOUND"],
  ["这个连接未获当前工作区实盘记录的读取权限。", "INSTALLATION_GRANT_REQUIRED"],
  ["此连接仅可查看凭据核验。如需余额与持仓，请本人在「系统 → Agent 接入」授权。", "ASSET_GRANT_REQUIRED"],
  ["此连接可读取原有账户资产。如需核验结果，请本人在「系统 → Agent 接入」新建账户读取连接。", "VERIFICATION_GRANT_REQUIRED"],
]);

class WorkbenchError extends Error {
  constructor(code, message, status = null) {
    super(message);
    this.details = {code, message, httpStatus: status};
  }
}
function httpFailure(status, message) {
  const [code, fallback] = failures[status] ?? ["WORKSPACE_UNAVAILABLE", "本机工作台暂时无法返回所需结果。"];
  return knownReasons.has(message)
    ? new WorkbenchError(knownReasons.get(message), message, status) : new WorkbenchError(code, fallback, status);
}
function safeError(error) {
  return error instanceof WorkbenchError ? error : new WorkbenchError("WORKSPACE_UNAVAILABLE", "本机工作台连接中断。");
}

function dashboard(path, body, signal) {
  const data = body === undefined ? null : Buffer.from(JSON.stringify(body), "utf8");
  return new Promise((resolve, reject) => {
    // The bearer is scoped to this loopback service. Never follow redirects or environment proxies.
    const request = http.request({
      hostname: "127.0.0.1", port, path: "/api/operations/v1/" + path, method: data ? "POST" : "GET",
      signal, agent: false, headers: {Authorization: "Bearer " + token, Accept: "application/json",
        ...(data && {"Content-Type": "application/json", "Content-Length": data.length})},
    }, response => {
      const chunks = [];
      let length = 0;
      response.on("error", reject);
      response.on("data", chunk => {
        length += chunk.length;
        if (length <= 2 * 1024 * 1024) chunks.push(chunk);
        else request.destroy(new WorkbenchError("RESULT_TOO_LARGE", "响应过大，请按页或单项读取。"));
      });
      response.on("end", () => {
        try {
          const data = Buffer.concat(chunks).toString("utf8");
          if (response.statusCode !== 200) {
            let reason;
            try { reason = JSON.parse(data)?.error; } catch {}
            throw httpFailure(response.statusCode, reason);
          }
          const value = JSON.parse(data);
          if (!value || typeof value !== "object" || Array.isArray(value)) {
            throw new WorkbenchError("INVALID_RESPONSE", "本机工作台返回的数据无法核对。");
          }
          resolve(value);
        } catch (error) {
          reject(error instanceof SyntaxError ? new WorkbenchError("INVALID_RESPONSE", "本机工作台返回的数据无法核对。") : error);
        }
      });
    });
    request.setTimeout(15000, () => request.destroy(new WorkbenchError("TIMEOUT", "工作台响应超时，请使用原请求标识核对结果。")));
    request.on("error", error => reject(error.code === "ECONNREFUSED"
      ? new WorkbenchError("WORKSPACE_OFFLINE", "本机工作台未连接，请打开工作台后重试。") : safeError(error)));
    request.end(data);
  });
}

const server = new Server({name: "alpha-execution", version: "1.0.0"}, {
  capabilities: {tools: {}},
  instructions: "先读交易状态或策略实例，核对来源、时效和可用操作。策略版本、实例和模拟运行分别记录。重试使用原请求标识。",
});
server.setRequestHandler(ListToolsRequestSchema, async (_request, extra) => {
  try {
    return await dashboard("tools", undefined, extra.signal);
  } catch (error) {
    const safe = safeError(error);
    throw new McpError(ErrorCode.InternalError, safe.message, safe.details);
  }
});
server.setRequestHandler(CallToolRequestSchema, async (request, extra) => {
  try {
    const result = await dashboard("call", {name: request.params.name, arguments: request.params.arguments ?? {}}, extra.signal);
    return {content: [{type: "text", text: JSON.stringify(result)}], structuredContent: result};
  } catch (error) {
    const safe = safeError(error);
    return {content: [{type: "text", text: safe.message}], structuredContent: {error: safe.details}, isError: true};
  }
});
await server.connect(new StdioServerTransport());
