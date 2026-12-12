"use client";

import { useEffect } from "react";
import { BootScreen, useInfernoMaybe } from "@/lib/session";

/** "/" -> the chat when signed in, otherwise the login page. */
export default function Home() {
  const ctx = useInfernoMaybe();
  useEffect(() => {
    if (ctx) window.location.replace(ctx.auth.isSignedIn() ? "/chat/" : "/login/");
  }, [ctx]);
  return <BootScreen label="Opening Inferno" />;
}
