import type { Organisation, Store } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { useI18n } from "../i18n";
import { useWorkspace } from "../state/Workspace";
import { Icon } from "../ui/Icon";

function Option({ title, detail, onChoose, icon }: { title: string; detail: string; onChoose: () => void; icon: "store" | "user" }) {
  return (
    <li>
      <button type="button" className="choice" onClick={onChoose}>
        <Icon name={icon} />
        <span><strong>{title}</strong><small>{detail}</small></span>
      </button>
    </li>
  );
}

/** Shown when it is not yet clear where the person is working: several organisations, or several stores. */
export function ChooseWorkspace({ organisations, stores }: { organisations?: Organisation[]; stores?: Store[] }) {
  const { t } = useI18n();
  const { selectOrganisation, selectStore } = useWorkspace();
  const { signOut } = useAuth();
  return (
    <div className="screen-center">
      <main className="card narrow">
        <p className="brand-large">StockPilot</p>
        <h1>{organisations ? t("choose.organisationTitle") : t("choose.storeTitle")}</h1>
        <p className="muted">{organisations ? t("choose.organisationIntro") : t("choose.storeIntro")}</p>
        <ul className="choices">
          {organisations?.map((o) => <Option key={o.tenant_id} icon="user" title={o.name} detail={t(`role.${o.role}`)} onChoose={() => selectOrganisation(o.tenant_id)} />)}
          {stores?.map((s) => <Option key={s.id} icon="store" title={s.name} detail={s.timezone.replace("_", " ")} onChoose={() => selectStore(s.id)} />)}
        </ul>
        <button type="button" className="button link" onClick={() => void signOut()}>{t("account.signOut")}</button>
      </main>
    </div>
  );
}
