// Lets `node --test` load a relay's `./sibling.js` imports from the `.ts` files beside it
// (the NanoClaw build resolves them the same way). Import this module before the relay:
//   await import("./ts-resolve.mjs"); const relay = await import("./argus-attach-relay.ts");
import { register } from "node:module";

const hooks = `export async function resolve(specifier, context, next) {
  try {
    return await next(specifier, context);
  } catch (error) {
    if (error.code === "ERR_MODULE_NOT_FOUND" && specifier.startsWith(".") && specifier.endsWith(".js"))
      return next(specifier.slice(0, -3) + ".ts", context);
    throw error;
  }
}`;
register(`data:text/javascript,${encodeURIComponent(hooks)}`);
