import { NextResponse, type NextRequest } from "next/server";

import { ariErrorMessage, getGrowthCast } from "@/src/core/ari-spine/brain-bridge";
import { getUiSession } from "@/src/core/auth/guard";

export const runtime = "nodejs";

// One demo's recording, for the replay on the Growth page. Creator only.
export async function GET(request: NextRequest, context: { params: Promise<{ demoId: string; castFile: string }> }) {
  const session = await getUiSession(request);
  if (!session || session.role !== "creator") {
    return NextResponse.json({ error: "Only the creator can watch demos." }, { status: 403 });
  }
  try {
    const { demoId, castFile } = await context.params;
    return NextResponse.json({ cast: await getGrowthCast(demoId, castFile) });
  } catch (error) {
    return NextResponse.json({ error: ariErrorMessage(error) }, { status: 404 });
  }
}
