import { useEffect, useState } from 'react';
import { fetchImageBlob } from '../api/client';

interface Props {
  docId: string;
  pageNum: number;
  width?: number;
  alt?: string;
  style?: React.CSSProperties;
  className?: string;
  loading?: 'lazy' | 'eager';
}

export default function AuthImage({ docId, pageNum, width, alt, style, className, loading }: Props) {
  const [src, setSrc] = useState<string | null>(null);
  // The image whose fetch failed: no endless spinner for a page that isn't there.
  const key = `${docId}:${pageNum}:${width ?? ''}`;
  const [failedKey, setFailedKey] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetchImageBlob(docId, pageNum, width)
      .then(url => { if (!cancelled) setSrc(url); })
      .catch(e => {
        if (cancelled) return;
        console.warn(`AuthImage fetch failed doc=${docId} page=${pageNum}:`, e);
        setFailedKey(`${docId}:${pageNum}:${width ?? ''}`);
      });
    return () => { cancelled = true; };
  }, [docId, pageNum, width]);

  if (failedKey === key && !src) {
    return <div className={className} style={{ ...style, background: 'var(--color-neutral-100)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 'var(--text-xs)', color: 'var(--color-neutral-500)' }}>
      No preview
    </div>;
  }

  if (!src) {
    return <div className={className} style={{ ...style, background: 'var(--color-neutral-100)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
      <span className="spinner spinner-sm" />
    </div>;
  }

  return <img src={src} alt={alt} style={style} className={className} loading={loading} />;
}
