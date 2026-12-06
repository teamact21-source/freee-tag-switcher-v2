// 同じブラウザのタブで接続を共有し、バックグラウンドのタイマーに依存しない。
const ports = new Set();
let running = false;

async function listen(token) {
  if (running) return;
  running = true;
  for (;;) {
    try {
      const response = await fetch('/api/browser-connection', {headers: {'X-FTS-Token': token}});
      if (response.status === 403) return;
      if (!response.ok) throw new Error('connection');
      const reader = response.body.getReader();
      while (!(await reader.read()).done) { /* サーバーが切断を検知するためのストリーム */ }
    } catch { /* 一時的な切断は再接続する */ }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
}

if ('onconnect' in self) {
  self.onconnect = ({ports: [port]}) => {
    ports.add(port);
    port.onmessage = ({data}) => {
      if (data.token) listen(data.token);
      else {
        ports.delete(port);
        port.close();
        if (!ports.size) self.close();
      }
    };
  };
} else {
  self.onmessage = ({data}) => listen(data.token);
}
