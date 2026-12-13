import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { apiPost } from "../api/client";
import AgentChatbot from "./AgentChatbot";
const driver = vi.hoisted(() => ({slot:0,open:true}));
vi.mock("react", async original => {
  const react = await original<typeof import("react")>();
  return {...react,useState:<T,>(initial:T | (()=>T)) => react.useState(driver.slot++ === 0 ? driver.open as T : initial)};
});
vi.mock("../api/hooks", () => ({useApi:()=>({data:{user:{display_name:"Test"}},loading:false,error:false})}));
vi.mock("../api/client", async original => ({...await original<typeof import("../api/client")>(),apiPost:vi.fn()}));
beforeEach(()=>{driver.slot=0;driver.open=true;vi.clearAllMocks();});
it("keeps the real chat form without a separate lookup panel",()=>{
  const html=renderToStaticMarkup(<AgentChatbot/>);
  expect(html).toContain('id="chatbot-popover"');
  expect(html).not.toContain('data-skill-connections="read-only"');
  expect(html).toContain('class="chatbot-footer"');
  expect(apiPost).not.toHaveBeenCalled();
});
it("does not mount the lookup while the real chatbot is closed",()=>{
  driver.open=false;
  const html=renderToStaticMarkup(<AgentChatbot/>);
  expect(html).not.toContain("data-skill-connections");
  expect(apiPost).not.toHaveBeenCalled();
});

