import { expect,it } from "vitest";
import { publicationRepos } from "./model";
it("keeps popular repositories ahead of alphabetically earlier low-star candidates",()=>{
 const items=Array.from({length:40},(_,i)=>({repo:`a/repo${i}`,stars:1}));
 expect(publicationRepos([...items,{repo:"z/popular",stars:10000}])).toHaveLength(40);
 expect(publicationRepos([...items,{repo:"z/popular",stars:10000}])[0]).toBe("z/popular");
});
it("deduplicates names with the greatest observed star count",()=>{
 expect(publicationRepos([{repo:"a/one",stars:1},{repo:"a/one",stars:50},{repo:"b/two",stars:20}])).toEqual(["a/one","b/two"]);
});
