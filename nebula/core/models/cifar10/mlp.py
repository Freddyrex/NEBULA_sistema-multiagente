import torch

from nebula.core.models.nebulamodel import NebulaModel


class CIFAR10ModelMLP(NebulaModel):
    """Flattened MLP baseline for RGB CIFAR10 images (3 × 32 × 32)."""

    def __init__(
        self,
        num_classes=10,
        learning_rate=1e-3,
        metrics=None,
        confusion_matrix=None,
        seed=None,
        data_type="Images",
    ):
        super().__init__(3, num_classes, learning_rate, metrics, confusion_matrix, seed)
        self.data_type = data_type
        self.example_input_array = torch.zeros(1, 3, 32, 32)
        self.learning_rate = learning_rate
        self.criterion = torch.nn.CrossEntropyLoss()
        self.l1 = torch.nn.Linear(3 * 32 * 32, 512)
        self.l2 = torch.nn.Linear(512, 256)
        self.l3 = torch.nn.Linear(256, num_classes)

    def forward(self, x):
        x = torch.flatten(x, start_dim=1)
        x = torch.relu(self.l1(x))
        x = torch.relu(self.l2(x))
        return self.l3(x)

    def configure_optimizers(self):
        optimizer_override = self.get_optimizer_override()
        if optimizer_override is not None:
            return optimizer_override
        optimizer = torch.optim.Adam(self.parameters(), lr=self.learning_rate)
        self._optimizer = optimizer
        return optimizer

    def get_learning_rate(self):
        return self.learning_rate

    def count_parameters(self):
        return sum(parameter.numel() for parameter in self.parameters() if parameter.requires_grad)

    def get_num_classes(self):
        return self.num_classes

    def get_data_type(self):
        return self.data_type
