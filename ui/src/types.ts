/**
 * 类型总入口（barrel）。
 *
 * V4.3.1-W45B：原来这张表 1,805 行、122 个导出，查找一个类型要翻半屏。现在按域拆进
 * `types/{common,discover,acquire,library,settings}.ts`，本文件只做 re-export——
 * 所有 `import ... from "./types"` / `"../types"` 的调用点**零改动**。
 *
 * 域之间互相引用时在各自文件里写 `import type { … } from "./<域>"`（类型导入会在
 * 编译期擦除，循环引用无害），不要回到这张 barrel 里引。
 */
export * from "./types/common";
export * from "./types/discover";
export * from "./types/acquire";
export * from "./types/library";
export * from "./types/settings";
