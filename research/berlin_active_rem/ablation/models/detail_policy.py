"""Residual PPO with a coverage prior; rewards never access the reference volume."""
import numpy as np
import torch
from learning.actor import Actor
from learning.ppo import Episode,optimize
from learning.detail import TRAIN,frozen,geometry

class DetailEpisode(Episode):
    def __init__(self,i,mapper):
        super().__init__(i,mapper)
        from pathlib import Path
        grid=geometry(Path(f'dataset/block{i}'))
        self.xyz=torch.from_numpy(grid[tuple(self.space.nodes.T)])
        z=self.space.nodes[:,0]
        self.world.w=np.select([z<=14,z<=26],[2.,1.35],default=1.).astype('f')

class Residual(Actor):
    def __init__(self):
        super().__init__(14)

    def forward(self,x,mask):
        logits,value=super().forward(x,mask)
        prior=4*x[:,:,0]+.6*x[:,:,10].clamp(0,2)
        return (prior+2*torch.tanh(logits/2)).masked_fill(~mask,-1e8),value

    @staticmethod
    def bonus(x):
        novelty=np.clip(1-x[:,1],0,1)
        variation=np.abs(x[:,11:]).mean(1).clip(0,1)
        return .6*novelty*(x[:,10].clip(0,2)+variation)

if __name__=='__main__':
    torch.manual_seed(344)
    mapper=frozen()
    envs=[DetailEpisode(i,mapper) for i in TRAIN]
    optimize(envs,Residual(),np.random.default_rng(344),84,'checkpoints/detail_ppo.pt')
