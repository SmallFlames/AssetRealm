import type { CSSProperties } from "react";
import { ArrowLeft } from "lucide-react";
import { Button } from "@/components/ui/button";
import "./not-found.css";

interface NotFoundProps {
  onHome: () => void;
  embedded?: boolean;
}

export default function NotFound({ onHome, embedded = false }: NotFoundProps) {
  return <section className={`not-found${embedded ? " not-found--embedded" : ""}`} aria-labelledby="not-found-heading">
    <div className="nf-stage" aria-hidden="true">
      <div className="nf-scene">
        <div className="nf-rail">{Array.from({ length: 20 }, (_, index) =>
          <span className="nf-stamp" key={index} style={{ "--stamp-index": index + 1 } as CSSProperties}>{index % 2 === 0 ? "4" : "0"}</span>
        )}</div>
        <div className="nf-world"><div className="nf-forward"><div className="nf-box">
          {Array.from({ length: 6 }, (_, index) => <div className="nf-wall" key={index} />)}
        </div></div></div>
      </div>
    </div>
    <div className="nf-message">
      <div className="nf-error-code">404</div>
      <h2 id="not-found-heading">这个页面暂时找不到了</h2>
      <p>页面可能已被移动，或你访问的地址有误。</p>
      <Button onClick={onHome} className="nf-home"><ArrowLeft size={14} />返回总览</Button>
    </div>
  </section>;
}
