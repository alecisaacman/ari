import { redirect } from "next/navigation";

import { Growth } from "@/src/components/hub/growth";
import { HubTop } from "@/src/components/hub/top";
import { TouchIdButton } from "@/src/components/hub/touch-id";
import { getUiSession } from "@/src/core/auth/guard";
import { hasPasskeys } from "@/src/core/auth/passkeys";
import { getGrowth } from "@/src/core/ari-spine/brain-bridge";

export const dynamic = "force-dynamic";

// Growth: ARI demoing its own features, run for real, so the system's growth is visible.
// Creator only.
export default async function GrowthRoute() {
  const session = await getUiSession();
  if (!session) {
    redirect("/login");
  }
  const creator = session.role === "creator";

  return (
    <main className="hub hub-wide">
      <HubTop active="growth" creator={creator} />
      {creator ? (
        <GrowthLoader />
      ) : (
        <section className="hub-panel hub-locked">
          <h2>Growth is for its creator</h2>
          <p className="hub-quiet">
            {hasPasskeys()
              ? "Unlock with Touch ID to see ARI's demos of itself."
              : "Set up Touch ID once on this Mac. After that, Touch ID unlocks this side and the password only opens Today."}
          </p>
          <TouchIdButton mode={hasPasskeys() ? "unlock" : "setup"} />
        </section>
      )}
    </main>
  );
}

async function GrowthLoader() {
  try {
    return <Growth growth={await getGrowth()} />;
  } catch (error) {
    return (
      <section className="hub-panel hub-down">
        <h2>The demos didn&apos;t load</h2>
        <p className="hub-quiet">{error instanceof Error ? error.message : "ARI didn't answer."}</p>
      </section>
    );
  }
}
