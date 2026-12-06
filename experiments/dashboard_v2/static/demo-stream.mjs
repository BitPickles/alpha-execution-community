import { demoFrames } from "./monitor-data.mjs";

function payload(event) {
  try { return JSON.parse(event.data); } catch { return null; }
}

export function demoStream({ valuation, critical, status, disconnectRehearsal = false }) {
  const start = Date.now();
  let source, watchdog, received = -1, seenAlert = false;

  function stop() {
    source?.close();
    source = null;
    clearTimeout(watchdog);
  }

  function connect() {
    stop();
    status(received < 0 ? "connecting" : "reconnecting");
    const connection = new EventSource("/api/demo-stream?start=" + start + (disconnectRehearsal ? "&fault=disconnect" : ""));
    source = connection;
    function watch() {
      clearTimeout(watchdog);
      watchdog = setTimeout(connect, 4000);
    }
    watch();
    connection.addEventListener("error", () => {
      if (source === connection) status("reconnecting");
    });
    connection.addEventListener("valuation", event => {
      if (source !== connection) return;
      const data = payload(event);
      if (!Number.isSafeInteger(data?.sequence) || data.sequence < Math.max(0, received) ||
          data.at !== start + data.sequence * 1000 || !Object.hasOwn(demoFrames, data.frame)) return;
      watch();
      status("connected");
      if (data.sequence === received) return;
      received = data.sequence;
      valuation(data);
    });
    connection.addEventListener("critical", event => {
      if (source !== connection || seenAlert) return;
      const data = payload(event);
      if (data?.id !== "rehearsal-" + start || !Number.isSafeInteger(data.at)) return;
      seenAlert = true;
      critical(data);
    });
  }

  return {
    start,
    connect,
    pause() {
      stop();
      status("paused");
    },
    close: stop,
  };
}
