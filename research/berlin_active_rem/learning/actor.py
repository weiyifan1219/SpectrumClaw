"""Batched masked actor-critic. The sensor receives only current positions."""
import numpy as np
import torch
from torch import nn
from scipy.spatial.distance import cdist
from online.policy import Airspace,SCALE,MOVES

class Actor(nn.Module):
    def __init__(self,width=10):
        super().__init__()
        self.greedy=False
        self.body=nn.Sequential(nn.Linear(width,32),nn.Tanh(),nn.Linear(32,32),nn.Tanh())
        self.policy=nn.Linear(32,1)
        self.value=nn.Linear(32,1)

    def forward(self,x,mask):
        h=self.body(x)
        return self.policy(h).squeeze(-1).masked_fill(~mask,-1e8),self.value(h.mean(1)).squeeze(-1)

class World:
    def __init__(self,space):
        self.p=space.nodes
        self.adj=np.zeros((len(self.p),6),int)
        for i in range(len(self.p)):
            ids=space.graph[i].indices
            self.adj[i]=i
            self.adj[i,:len(ids)]=ids
        d=cdist(self.p*SCALE,self.p*SCALE)
        self.cover=np.exp(-.5*(d/22)**2).astype('f')
        self.w=np.where(self.p[:,0]<=20,1.5,1.).astype('f')

    def rollout(self,model,start,sensor,training,moves=MOVES,belief=None):
        pos=start.copy()
        b=len(pos)
        row=np.arange(b)
        covered=np.zeros((b,len(self.p)),np.float32)
        visited=np.zeros_like(covered,dtype=bool)
        data=[]; path=[]; samples=[]
        prev=pos.copy()
        for t in range(moves+1):
            obs=sensor(self.p[pos])
            path.append(pos.copy());samples.append(obs)
            visited[row,pos]=True
            covered=np.maximum(covered,self.cover[pos])
            if t==moves: break
            near=self.adj[pos]
            legal=(near!=pos[:,None])&~visited[row[:,None],near]
            # If boxed in, traverse visited edges to the nearest unsampled node.
            for r in np.flatnonzero(~legal.any(1)):
                queue=[pos[r]]; seen={pos[r]}
                for k in queue:
                    if not visited[r,k]:
                        near[r,0]=k;legal[r,0]=True;break
                    for j in self.adj[k]:
                        if j not in seen: seen.add(j);queue.append(j)
            delta=(self.p[near]-self.p[pos,None])*SCALE/9.375
            forward=((self.p[pos]-self.p[prev])*SCALE/9.375)[:,None,:]
            gains=np.maximum(self.cover[near]-covered[:,None,:],0)@self.w
            change=np.zeros(b) if not t else np.nan_to_num(abs(obs-samples[-2]).mean(1)/5).clip(0,2)
            x=np.stack([gains/15,covered[row[:,None],near],self.p[near,0]/56,
                        delta[:,:,0],(forward*delta).sum(2),
                        np.abs(self.p[near,:,] - 32).max(2)/32,
                        ((32-self.p[pos,None])*delta).sum(2)/32,
                        np.broadcast_to(change[:,None],near.shape),
                        np.full(near.shape,t/moves),legal.astype(float)],2)
            if belief is not None:
                extra=belief(path,samples,near)
                x=np.concatenate([x,extra],axis=2)
            x=torch.tensor(x,dtype=torch.float32);mask=torch.tensor(legal)
            with torch.no_grad():
                logits,_=model(x,mask)
                a=torch.multinomial(logits.softmax(-1),1).flatten() if training else logits.argmax(1)
            if model.greedy:
                a=torch.tensor(np.where(legal,gains,-np.inf).argmax(1))
            pick=a.numpy()
            nxt=near[row,pick]
            reward=gains[row,pick]/20-.05*(delta[row,pick,0]!=0)
            if belief is not None:
                if hasattr(model,'bonus'):
                    reward+=model.bonus(x.numpy()[row,pick])
                else:
                    reward+=.22*extra[row,pick,0].clip(0,2)
            data.append((x,mask,a,torch.tensor(reward,dtype=torch.float32)))
            prev,pos=pos,nxt
        return data,self.p[np.stack(path,1)],np.stack(samples,1)
