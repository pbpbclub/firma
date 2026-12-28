// Свёрнутый раздел одной строкой: название, короткий ответ справа, подробности по
// нажатию. Содержимое монтируется только раскрытым — лишних запросов нет.
import { useState, type ReactNode } from "react";
import { CaretDown } from "@phosphor-icons/react";
import { useIsMobile, M } from "./responsive";
import { SP } from "./type";

export function Fold({ title, note, children, defaultOpen = false, padX, sub }: {
  title: ReactNode; note?: ReactNode; sub?: ReactNode; children: ReactNode; defaultOpen?: boolean; padX?: number;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const isMobile = useIsMobile();
  const x = padX ?? (isMobile ? M.pageX : SP.pageX);
  return (
    <div style={{ borderBottom: "1px solid #F2EFE9" }}>
      <button type="button" onClick={() => setOpen(v => !v)} aria-expanded={open}
        style={{ width: "100%", display: "flex", alignItems: "center", gap: 12, padding: `${SP.rowY}px ${x}px`, minHeight: 42,
                 background: "none", border: "none", cursor: "pointer", fontFamily: "inherit", textAlign: "left" }}>
        <span style={{ flex: 1, minWidth: 0 }}>
          <span style={{ fontSize: isMobile ? 14 : 13, fontWeight: 500, color: "#1A1A1A" }}>{title}</span>
          {sub && <span style={{ display: "block", fontSize: 11, color: "#6B6355", marginTop: 2 }}>{sub}</span>}
        </span>
        {note != null && <span style={{ fontSize: 11, color: "#6B6355", textAlign: "right" }}>{note}</span>}
        <CaretDown size={13} style={{ color: "#6B6355", flexShrink: 0, transform: open ? "rotate(180deg)" : "none", transition: "transform 0.15s" }} />
      </button>
      {open && <div style={{ padding: `0 ${x}px 16px` }}>{children}</div>}
    </div>
  );
}
