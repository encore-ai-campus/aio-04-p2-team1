import { t } from "../../i18n";
import type { Topic } from "./api";

/** Keep every topic reachable without letting a large result set dominate the page. */
export function RadarTopics({ topics, selected, loading, error, onSelect, title, labelTopic, emptyLabel, note, onClear }: {
  topics: Topic[]; selected: string | null; loading: boolean; error: boolean; onSelect: (topic: string) => void;
  title?: string; labelTopic?: (topic: string) => string; emptyLabel?: string; note?: string; onClear?: () => void;
}) {
  const preview = topics.slice(0, 5);
  const remaining = topics.slice(5);
  const chip = (item: Topic) => <button type="button" key={item.topic}
    className={`topic-item${selected === item.topic ? " selected" : ""}`} aria-pressed={selected === item.topic}
    onClick={() => onSelect(item.topic)}>
    <span className="topic-name"># {labelTopic ? labelTopic(item.topic) : item.topic}</span><span className="topic-count num">{item.count}</span>
  </button>;
  return <section className="radar-topics-bar" aria-label={title || t("radar.topicsTitle")}>
    <div className="radar-topics-heading">
      <h2 className="radar-topics-label">{title || t("radar.topicsTitle")}</h2>
      {selected && !onClear && <span className="panel-sub"># {labelTopic ? labelTopic(selected) : selected}</span>}
    </div>
    {note && <p className="radar-topics-note panel-sub">{note}</p>}
    <div className="radar-topics-preview">
      {onClear && <button type="button" className={`topic-item${selected === null ? " selected" : ""}`} aria-pressed={selected === null} onClick={onClear}>{t("common.all")}</button>}
      {!loading && !error && preview.map(chip)}
    </div>
    {loading ? <p role="status">{t("radar.loading")}</p> : error ? <p role="status">{t("radar.topicsFail")}</p>
      : !topics.length ? <p>{emptyLabel || t("radar.topicsEmpty")}</p> : <>
        {!!remaining.length && <details className="radar-topics-more">
          <summary aria-label={t("radarUi.toggleTopics")}>
            <span className="radar-topics-expand">{t("radarUi.expandTopics")}</span>
            <span className="radar-topics-collapse">{t("radarUi.collapseTopics")}</span>
          </summary>
          <div className="radar-topics-preview">{remaining.map(chip)}</div>
        </details>}
      </>}
  </section>;
}
