import { t } from "../i18n";

interface PagerProps {
  canPrev: boolean;
  canNext: boolean;
  onPrev: () => void;
  onNext: () => void;
  /** 로딩 중이면 이전/다음 버튼을 모두 비활성화한다. */
  loading?: boolean;
}

/** 커서 페이지네이션의 이전/다음 버튼 — 목록 페이지 공용. */
export function Pager({ canPrev, canNext, onPrev, onNext, loading = false }: PagerProps) {
  return (
    <>
      <button disabled={!canPrev || loading} onClick={onPrev}>
        {t("pager.prev")}
      </button>
      <button disabled={!canNext || loading} onClick={onNext}>
        {t("pager.next")}
      </button>
    </>
  );
}
