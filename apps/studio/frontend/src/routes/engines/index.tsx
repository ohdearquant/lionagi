import { createFileRoute, redirect } from "@tanstack/react-router";
import { preserveRetiredSearch, retiredRedirect } from "@/lib/retiredRoutes";

export const Route = createFileRoute("/engines/")({
  validateSearch: preserveRetiredSearch,
  beforeLoad: ({ search }) => {
    // The Library has no engine tab, so the retired engine list opens the Library.
    throw redirect(retiredRedirect("/library", search));
  },
  component: () => null,
});
