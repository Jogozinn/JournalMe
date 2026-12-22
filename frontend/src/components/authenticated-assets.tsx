"use client";

import { type MouseEvent, useEffect, useRef, useState } from "react";

import { apiBlob } from "@/lib/api";

type ImageProps = { path: string; alt: string; retry?: boolean };

export function AuthenticatedImage(props: ImageProps) {
  return <ImageRequest key={props.path} {...props} />;
}

function ImageRequest({ path, alt, retry = true }: ImageProps) {
  const placeholder = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [source, setSource] = useState<string>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const node = placeholder.current;
    if (!node || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry?.isIntersecting) return;
      setVisible(true);
      observer.disconnect();
    }, { rootMargin: "200px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!visible) return;
    const request = new AbortController();
    let objectUrl: string | undefined;
    const timeout = window.setTimeout(() => {
      request.abort();
      setFailed(true);
    }, 15_000);
    void apiBlob(path, request.signal)
      .then((blob) => {
        if (request.signal.aborted) return;
        if (!blob.type.startsWith("image/") || blob.size === 0) {
          setFailed(true);
          return;
        }
        objectUrl = URL.createObjectURL(blob);
        setSource(objectUrl);
      })
      .catch(() => {
        if (!request.signal.aborted) setFailed(true);
      })
      .finally(() => window.clearTimeout(timeout));
    return () => {
      window.clearTimeout(timeout);
      request.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, visible, attempt]);

  if (failed) {
    return (
      <div className="screenshot-loading muted">
        <span>Image unavailable</span>
        {retry && <button type="button" className="button quiet" onClick={() => {
          setSource(undefined);
          setFailed(false);
          setAttempt((current) => current + 1);
        }}>Retry image</button>}
      </div>
    );
  }
  if (!source) return <div ref={placeholder} className="screenshot-loading muted">{visible ? "Loading image…" : null}</div>;
  // Blob URLs are created from bytes returned by the authenticated FastAPI API.
  // eslint-disable-next-line @next/next/no-img-element
  return <img src={source} alt={alt} decoding="async" onError={() => setFailed(true)} />;
}

export function AuthenticatedDownloadLink({
  path,
  filename,
  children,
  className = "button",
  disabled = false,
}: {
  path: string;
  filename: string;
  children: React.ReactNode;
  className?: string;
  disabled?: boolean;
}) {
  const [downloading, setDownloading] = useState(false);
  const [failed, setFailed] = useState(false);

  async function download(event: MouseEvent<HTMLAnchorElement>) {
    event.preventDefault();
    if (disabled || downloading) return;
    setDownloading(true);
    setFailed(false);
    try {
      const objectUrl = URL.createObjectURL(await apiBlob(path));
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = filename;
      link.click();
      URL.revokeObjectURL(objectUrl);
    } catch {
      setFailed(true);
    } finally {
      setDownloading(false);
    }
  }

  return (
    <a
      className={`${className}${disabled ? " disabled" : ""}`}
      href="#"
      aria-disabled={disabled}
      onClick={(event) => void download(event)}
    >
      {downloading ? "Preparing…" : failed ? "Download failed" : children}
    </a>
  );
}
