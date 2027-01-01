import { Link } from "react-router-dom";
import { useI18n } from "../i18n";
import { homeFor } from "../routes";
import { useReady } from "../state/Workspace";
import { PageHeader } from "../ui/PageHeader";

export function NotFound() {
  const { t } = useI18n();
  const { role } = useReady();
  return (
    <>
      <PageHeader title={t("notfound.title")} />
      <p>{t("notfound.body")}</p>
      <Link className="button" to={homeFor(role)}>{t("notfound.home")}</Link>
    </>
  );
}

export function NotAllowed() {
  const { t } = useI18n();
  const { role } = useReady();
  return (
    <>
      <PageHeader title={t("forbidden.title")} />
      <p>{t("forbidden.body", { role: t(`role.${role}`) })}</p>
      <Link className="button" to={homeFor(role)}>{t("notfound.home")}</Link>
    </>
  );
}
