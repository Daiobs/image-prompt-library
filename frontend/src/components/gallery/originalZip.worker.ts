import { zipSync } from 'fflate';

// STORE with sizes and CRCs in the local headers also works with readers
// that cannot stream uncompressed entries with trailing data descriptors.
self.onmessage = ({ data }: MessageEvent<Record<string, Uint8Array>>) => {
  const archive = zipSync(data, { level: 0 });
  self.postMessage(new Blob([archive], { type: 'application/zip' }));
};
